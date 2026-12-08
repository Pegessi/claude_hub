"""Worker stream watching, delivery receipts, and utterance helpers for VoiceSession."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    Optional,
    Protocol,
    Union,
)

from ...models import AgentStreamEvent, AgentStreamEventType
from .activity import ActivitySnapshot, event_anchor
from .companion import VoiceCompanion
from .speech_text import DirectStreamNarrator, speakable

logger = logging.getLogger(__name__)
_CJK = re.compile(r"[\u4e00-\u9fff]")
RELAY_FAILED_ZH = "转交失败了，请查看文字提示。"
RELAY_FAILED_EN = "Delivery failed. Please check the message."
SPOKEN_INPUT_NOTE = (
    "[Voice input via speech recognition; technical terms may be homophone errors, "
    "e.g. 用力 for 用例. Interpret by context and ask if the meaning is unclear.]\n"
)

SendJson = Callable[[Dict[str, Any]], Awaitable[None]]
SendBytes = Callable[[bytes], Awaitable[None]]


class ChatBridge(Protocol):
    async def snapshot(self, tab_id: str) -> ActivitySnapshot: ...

    async def matches(self, tab_id: str, since: int, anchor: str) -> bool: ...

    def updates(
        self, tab_id: str, since: int, anchor: str = ""
    ) -> AsyncIterator[ActivitySnapshot]: ...

    async def relay(self, tab_id: str, text: str, call_id: str) -> Dict[str, Any]: ...

    async def direct(self, tab_id: str, text: str, call_id: str) -> Dict[str, Any]: ...

    async def events(
        self, tab_id: str, since: int, anchor: str = ""
    ) -> tuple[list[AgentStreamEvent], int, str, bool]: ...

    async def receipt(self, tab_id: str, message_id: str) -> Dict[str, Any]: ...


@dataclass
class _Utterance:
    samples: Any
    overlapping: bool = False
    spoken_text: str = ""
    generation: int = 0
    capture_rms: Optional[float] = None
    bypass_wake: bool = False


@dataclass
class _Typed:
    text: str
    call_id: str
    spoken: bool = False


@dataclass
class _Notice:
    status: str


@dataclass
class _Speech:
    text: str
    epoch: int


@dataclass
class _AcceptedInput:
    text: str
    response: Dict[str, Any]


@dataclass
class _DirectTurnState:
    key: str
    turn_id: str
    epoch: int
    narrator: DirectStreamNarrator
    saw_delta: bool = False
    emitted: bool = False
    interrupted: bool = False
    raw_turn_text: str = ""
    raw_segment_text: str = ""


_Input = Union[_Typed, _Notice]


def _segment_acoustics(
    samples: Any, capture_rms: Optional[float] = None
) -> tuple[Optional[float], Optional[float]]:
    """Compute active speech RMS and duration for a VAD segment when numeric."""
    if samples is None or isinstance(samples, (str, bytes)):
        return capture_rms, None
    try:
        import numpy as np

        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    except Exception:
        return capture_rms, None
    n = int(arr.size)
    if n == 0:
        return capture_rms, None
    whole_rms = float(np.sqrt(np.mean(np.square(arr))))
    if whole_rms <= 0.0:
        return capture_rms, None
    duration = n / 16000.0
    # Measure active 20 ms windows so trailing VAD silence does not dilute RMS.
    win = 320
    if n >= win:
        trimmed = arr[: n - (n % win)].reshape(-1, win)
        win_rms = np.sqrt(np.mean(np.square(trimmed), axis=1))
        peak = float(np.max(win_rms))
        active = win_rms[win_rms >= max(0.005, peak * 0.25)]
        active_rms = float(np.mean(active)) if active.size else whole_rms
    else:
        active_rms = whole_rms
    return active_rms, duration


def _merge_utterance_samples(first: Any, second: Any, *, max_samples: int) -> Optional[Any]:
    """Concatenate two 1D numpy audio segments with 120 ms of natural silence between them."""
    try:
        import numpy as np
    except ImportError:
        return None
    if not isinstance(first, np.ndarray) or not isinstance(second, np.ndarray):
        return None
    if first.ndim != 1 or second.ndim != 1:
        return None
    gap_len = 1920
    if len(first) + gap_len + len(second) > max_samples:
        return None
    gap = np.zeros(gap_len, dtype=np.float32)
    return np.concatenate(
        [first.astype(np.float32, copy=False), gap, second.astype(np.float32, copy=False)]
    )


def _speech_chunks(text: str, limit: int = 120, *, first_limit: int = 48) -> list[str]:
    """Start audio with a short clause, then amortize synthesis over larger chunks."""
    chunks: list[str] = []
    text = text.strip()
    while text:
        size = first_limit if not chunks else limit
        if len(text) <= size:
            chunks.append(text)
            break
        breaks = list(re.finditer(r"[。！？!?；;：:，,\s]|\.(?=\s)", text[:size]))
        minimum = 12 if not chunks else size // 2
        end = breaks[-1].end() if breaks and breaks[-1].end() >= minimum else size
        chunks.append(text[:end].strip())
        text = text[end:].lstrip()
    return chunks


class _SessionWorkerWatcherMixin:
    tab_id: str
    bridge: ChatBridge
    companion: Optional[VoiceCompanion]
    announce_turns: bool
    poll_seconds: float
    audio_output: bool
    audio_available: bool
    _initial_cursor: Optional[int]
    _initial_anchor: str
    _seen_turns: set[str]
    _direct_turn: Optional[_DirectTurnState]
    _speech_epoch: int
    _reply_id: str
    _suppressed_reply: bool
    _state: Optional[str]
    _notice_queued: bool
    _deliveries: dict[str, dict[str, Any]]
    _seen_inputs: OrderedDict[str, _AcceptedInput]
    _awaiting_direct_reply: bool
    _wake_policy: Any
    _woken_turn_active: bool
    _input_id: str
    _input_spoken: bool

    if TYPE_CHECKING:

        def _has_pending_assistant_output(self) -> bool: ...

        async def _enter_follow_up(self, *, reason: str = "reply_finished") -> None: ...

    async def send(
        self,
        payload: Dict[str, Any],
        audio: Optional[bytes] = None,
        *,
        input_generation: Optional[int] = None,
    ) -> None:
        raise NotImplementedError

    async def state(self, value: str) -> None:
        raise NotImplementedError

    async def interrupt(self) -> None:
        raise NotImplementedError

    async def _speak(self, text: str, *, record: bool = True, epoch: Optional[int] = None) -> None:
        raise NotImplementedError

    async def _enqueue(self, item: _Input) -> bool:
        raise NotImplementedError

    async def _direct(self, text: str, *, spoken: bool = False) -> None:
        payload = SPOKEN_INPUT_NOTE + text if spoken else text
        try:
            receipt = await self.bridge.direct(self.tab_id, payload, f"voice-{self._input_id}")
        except Exception as exc:
            self._awaiting_direct_reply = False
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
        if (
            self._wake_policy.enabled
            and self._woken_turn_active
            and self.announce_turns
            and receipt.get("state") in {"queued", "waiting", "dispatching", "accepted"}
        ):
            self._awaiting_direct_reply = True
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
        await self._speak(text, record=False)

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

    async def _emit_direct_clauses(self, turn: _DirectTurnState, clauses: list[str]) -> None:
        for clause in clauses:
            if not clause:
                continue
            if turn.interrupted or turn.epoch != self._speech_epoch:
                turn.interrupted = True
                return
            if not turn.emitted:
                turn.emitted = True
                self._reply_id = turn.turn_id
                self._suppressed_reply = False
                if self._state == "listening" and self.audio_output and self.audio_available:
                    await self.state("speaking")
                await self.send({"type": "reply_start", "turn_id": turn.turn_id})
            else:
                self._reply_id = turn.turn_id
            await self._speak(clause, epoch=turn.epoch)
            if turn.epoch != self._speech_epoch:
                turn.interrupted = True
                return

    def _ensure_direct_turn(self, turn_id: Optional[str]) -> _DirectTurnState:
        event_key = turn_id or ""
        turn = self._direct_turn
        if turn is None or (event_key and turn.key and event_key != turn.key):
            turn = _DirectTurnState(
                key=event_key,
                turn_id=turn_id or uuid.uuid4().hex[:12],
                epoch=self._speech_epoch,
                narrator=DirectStreamNarrator(),
            )
            self._direct_turn = turn
        elif turn_id and not turn.key:
            turn.key = turn_id
            if not turn.emitted:
                turn.turn_id = turn_id
        return turn

    async def _watch_worker(self) -> None:
        last: Optional[ActivitySnapshot] = None
        cursor = self._initial_cursor
        anchor = self._initial_anchor
        while True:
            try:
                current = await self.bridge.snapshot(self.tab_id)
                if last is None or current.running != last.running:
                    await self.send({"type": "worker", "running": current.running})
                if self.companion is None:
                    if cursor is None:
                        cursor = current.last_sequence
                        anchor = current.cursor_anchor or ""
                    events, cursor, anchor, reset = await self.bridge.events(
                        self.tab_id, cursor, anchor
                    )
                    if reset:
                        self._direct_turn = None
                        await self.interrupt()
                    for event in events:
                        if event.payload.get("subagent_thread") or event.payload.get("plan"):
                            continue
                        event_key = event.turn_id or ""
                        if event.type == AgentStreamEventType.TURN_STARTED:
                            self._direct_turn = _DirectTurnState(
                                key=event_key,
                                turn_id=event.turn_id or uuid.uuid4().hex[:12],
                                epoch=self._speech_epoch,
                                narrator=DirectStreamNarrator(),
                            )
                            continue
                        if event.type == AgentStreamEventType.TOOL_CALL_STARTED:
                            if self._direct_turn is not None and (
                                not event_key or event_key == self._direct_turn.key
                            ):
                                self._direct_turn.raw_segment_text = ""
                                if (
                                    self.announce_turns
                                    and not self._direct_turn.interrupted
                                    and self._direct_turn.epoch == self._speech_epoch
                                ):
                                    await self._emit_direct_clauses(
                                        self._direct_turn,
                                        self._direct_turn.narrator.feed("\n"),
                                    )
                            continue
                        if event.type == AgentStreamEventType.TEXT_DELTA:
                            if not self.announce_turns:
                                continue
                            turn = self._ensure_direct_turn(event.turn_id)
                            if turn.epoch != self._speech_epoch:
                                turn.interrupted = True
                            if turn.interrupted:
                                continue
                            delta = str(event.payload.get("text") or "")
                            if not delta:
                                continue
                            turn.saw_delta = True
                            turn.raw_turn_text += delta
                            turn.raw_segment_text += delta
                            await self._emit_direct_clauses(turn, turn.narrator.feed(delta))
                            continue
                        if event.type != AgentStreamEventType.TURN_COMPLETED:
                            continue
                        identity = event_anchor(event)
                        if identity in self._seen_turns:
                            continue
                        self._seen_turns.add(identity)
                        self._awaiting_direct_reply = False
                        active = self._direct_turn
                        same_turn = active is not None and (
                            not event_key or not active.key or event_key == active.key
                        )
                        self._direct_turn = None
                        if not self.announce_turns:
                            if (
                                self._wake_policy.enabled
                                and self._woken_turn_active
                                and not self._has_pending_assistant_output()
                            ):
                                await self._enter_follow_up(reason="direct_turn_completed")
                            continue
                        if same_turn:
                            assert active is not None
                            if active.epoch != self._speech_epoch:
                                active.interrupted = True
                            if active.interrupted:
                                continue
                        raw_final = str(
                            event.payload.get("final_text")
                            or event.payload.get("assistant_text")
                            or ""
                        )
                        text = raw_final.strip()
                        if same_turn and active is not None and active.emitted:
                            extra: list[str] = []
                            if raw_final:
                                if active.raw_turn_text and raw_final.startswith(
                                    active.raw_turn_text
                                ):
                                    suffix = raw_final[len(active.raw_turn_text) :]
                                    if suffix:
                                        extra.extend(active.narrator.feed(suffix))
                                elif active.raw_segment_text and raw_final.startswith(
                                    active.raw_segment_text
                                ):
                                    suffix = raw_final[len(active.raw_segment_text) :]
                                    if suffix:
                                        extra.extend(active.narrator.feed(suffix))
                            extra.extend(active.narrator.finish())
                            await self._emit_direct_clauses(active, extra)
                        elif same_turn and active is not None and active.saw_delta:
                            if event.turn_id:
                                active.turn_id = event.turn_id
                            if text:
                                cleaned = speakable(text)
                                if cleaned:
                                    await self._emit_direct_clauses(active, [cleaned])
                            else:
                                await self._emit_direct_clauses(active, active.narrator.finish())
                        elif text:
                            fallback = _DirectTurnState(
                                key=event_key,
                                turn_id=event.turn_id or uuid.uuid4().hex[:12],
                                epoch=self._speech_epoch,
                                narrator=DirectStreamNarrator(),
                            )
                            cleaned = speakable(text)
                            if cleaned:
                                await self._emit_direct_clauses(fallback, [cleaned])
                        if (
                            self._wake_policy.enabled
                            and self._woken_turn_active
                            and not self._has_pending_assistant_output()
                        ):
                            await self._enter_follow_up(reason="direct_turn_completed")
                    await self._refresh_deliveries()
                elif (
                    last is not None
                    and current.last_turn_status is not None
                    and (last.running or last.last_turn_id != current.last_turn_id)
                    and not current.running
                    and self.announce_turns
                    and not self._notice_queued
                ):
                    self._notice_queued = await self._enqueue(_Notice(current.last_turn_status))
                last = current
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Voice worker poll failed", exc_info=True)
            await asyncio.sleep(self.poll_seconds)

    async def _refresh_deliveries(self) -> None:
        for message_id, previous in list(self._deliveries.items()):
            receipt = await self.bridge.receipt(self.tab_id, message_id)
            if receipt.get("state") != previous.get("state") or receipt.get(
                "waiting_reason"
            ) != previous.get("waiting_reason"):
                record = {**previous, **receipt, "call_id": previous["call_id"]}
                self._deliveries[message_id] = record
                response = {"type": "delivery", **record}
                accepted = self._seen_inputs.get(previous["call_id"])
                if accepted is not None:
                    accepted.response = response
                await self.send(response)
                await self._announce_delivery(record)
            if receipt.get("state") in {"completed", "failed", "cancelled", "uncertain"}:
                self._deliveries.pop(message_id, None)
                if (
                    receipt.get("state") in {"failed", "cancelled", "uncertain"}
                    and not self._deliveries
                    and self._awaiting_direct_reply
                ):
                    self._awaiting_direct_reply = False
                    if (
                        self._wake_policy.enabled
                        and self._woken_turn_active
                        and not self._has_pending_assistant_output()
                    ):
                        await self._enter_follow_up(reason="delivery_settled")
