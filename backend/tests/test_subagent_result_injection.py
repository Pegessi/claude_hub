"""Lossless in-place delivery of background sub-agent results into a live turn.

The contract under test: a finished background sub-agent either joins the
active parent turn through the provider's native steering channel, or it parks
until that turn's guard is released. No branch may cancel or replace in-flight
provider work, and every rejection keeps the transcript untouched.
"""

from __future__ import annotations

import asyncio
import importlib
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, cast

import pytest

import claude_hub.services.agent_stream.tailer as tailer_module
import claude_hub.services.subagents as subagents_module
from claude_hub.models import (
    AgentStreamEventType,
    AgentType,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    SessionKind,
    WorkspaceSessionRole,
)
from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter
from claude_hub.services.agent_stream.native import ProviderSession
from claude_hub.services.agent_stream.runtime.values import NativeSteerUnavailable
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.agent_stream.tailer import SessionTailer
from claude_hub.services.chat_message_inbox import ChatMessageInbox, InboxError, InboxTarget


@pytest.fixture(autouse=True)
def _isolated_tailer_globals(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    wm = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(tailer_module, "_TAILER_MANAGERS", weakref.WeakSet())
    monkeypatch.setattr(tailer_module, "_HARD_FAILED_SESSION_IDS", set())
    monkeypatch.setattr(tailer_module, "_DELETION_FENCED_SESSION_IDS", set())
    monkeypatch.setattr(tailer_module, "_PROVIDER_FENCED_SESSION_IDS", set())
    monkeypatch.setattr(tailer_module, "_RETIRING_TAILER_IDS", set())
    previous_service = subagents_module._service
    subagents_module.set_subagent_service(None)
    try:
        yield tmp_path
    finally:
        subagents_module.set_subagent_service(previous_service)


def _make_session(*, session_id: str = "sess-inject", tab_id: str = "tab-inject") -> ManagedSession:
    now = datetime.now(timezone.utc)
    return ManagedSession(
        id=session_id,
        workspace_id="ws-inject",
        tab_id=tab_id,
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.IDLE,
        title="Inject Test",
        workspace_path="/tmp",
        tmux_session="inert",
        target=ExecutionTarget.LOCAL,
        solo_mode=False,
        created_at=now,
        updated_at=now,
    )


class _SteerTransport:
    """Minimal transport whose only interesting behaviour is accepted steering."""

    def __init__(self, session: ManagedSession, *, steerable: bool = True) -> None:
        self.session = session
        self._started = True
        self._handshake_complete = True
        self._records: asyncio.Queue[Any] = asyncio.Queue()
        self.eof_is_fatal = True
        self.supports_active_steering = steerable
        self.active_thread_id = "main-inject"
        self._turn_in_flight = False
        self._stdout_generation = 0
        self.exit_error: Optional[str] = None
        self.last_error: Optional[str] = None
        self.cancel_called = False
        self.steer_should_succeed = True
        self.steered_texts: List[str] = []
        self.sent_messages: List[str] = []

    def can_steer_in_place(self) -> bool:
        return bool(self.supports_active_steering and self._turn_in_flight)

    def has_pending_background_work(self) -> bool:
        return False

    def accepts_notification(self, record: Dict[str, Any]) -> bool:
        return True

    def maybe_capture_conversation_id(self, record: Dict[str, Any]) -> None:
        pass

    async def start(self) -> None:
        self._started = True

    def _invalidate_stdout_stream(self) -> None:
        self._stdout_generation += 1

    async def stop(self) -> None:
        self._turn_in_flight = False

    async def cancel_active_turn(self) -> None:
        self.cancel_called = True
        self._invalidate_stdout_stream()
        self._turn_in_flight = False

    async def read_line(self) -> Optional[Dict[str, Any]]:
        return cast(Optional[Dict[str, Any]], await self._records.get())

    async def send_message(self, text: str, images: List[bytes]) -> None:
        self._turn_in_flight = True
        self.sent_messages.append(text)

    async def steer_active_turn(self, text: str, images: Optional[List[bytes]] = None) -> bool:
        if not self.can_steer_in_place():
            return False
        self.steered_texts.append(text)
        return self.steer_should_succeed

    async def answer_pending_question(
        self, answers: List[Dict[str, Any]], *, expected_call_id: Optional[str] = None
    ) -> bool:
        return False

    @property
    def turn_in_flight(self) -> bool:
        return self._turn_in_flight

    def acknowledge_turn_complete(self) -> None:
        self._turn_in_flight = False

    def acknowledge_provider_turn_started(self) -> None:
        self._turn_in_flight = True


def _as_provider_session(transport: _SteerTransport) -> ProviderSession:
    return cast(ProviderSession, transport)


async def _drain(queue: asyncio.Queue[Any]) -> List[Any]:
    events: List[Any] = []
    while True:
        try:
            events.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            return events


@pytest.mark.asyncio
async def test_inject_joins_the_active_turn_without_cancelling(tmp_path: Path) -> None:
    session = _make_session()
    transport = _SteerTransport(session)
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("initial prompt", [], client_turn_id="turn-old")
        assert (await _drain(queue))[-1].type == AgentStreamEventType.TURN_STARTED
        epoch_before = tailer._run_epoch

        await tailer.send_message(
            "[Hub Sub-agent Result]\nanswer",
            [],
            client_turn_id="hub-message-1",
            delivery="inject",
            turn_metadata={"origin": "hub_message", "hub_message": {"message_id": "m1"}},
        )

        assert transport.steered_texts == ["[Hub Sub-agent Result]\nanswer"]
        assert transport.sent_messages == ["initial prompt"]
        assert transport.cancel_called is False
        assert tailer._run_epoch == epoch_before + 1
        assert tailer._active_turn_id == "hub-message-1"

        events = await _drain(queue)
        kinds = [(event.type, event.turn_id) for event in events]
        assert (AgentStreamEventType.TURN_COMPLETED, "turn-old") in kinds
        assert (AgentStreamEventType.TURN_STARTED, "hub-message-1") in kinds
        boundary = next(event for event in events if event.turn_id == "turn-old")
        assert boundary.payload["status"] == "cancelled"
        assert boundary.payload["steered"] is True
        assert boundary.payload["injected"] is True
        assert boundary.payload["superseded_by_turn_id"] == "hub-message-1"
    finally:
        tailer.unsubscribe(queue)
        await tailer.stop()


@pytest.mark.asyncio
async def test_injected_rejection_publishes_nothing_and_never_cancels() -> None:
    session = _make_session()
    transport = _SteerTransport(session)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        store=AgentStreamStore(session.workspace_id, session.id),
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("initial prompt", [], client_turn_id="turn-old")
        await _drain(queue)
        transport.steer_should_succeed = False
        epoch_before = tailer._run_epoch

        with pytest.raises(NativeSteerUnavailable) as exc:
            await tailer.send_message(
                "background result",
                [],
                client_turn_id="hub-message-2",
                delivery="inject",
                turn_metadata={"origin": "hub_message"},
            )

        assert exc.value.authoritative_unaccepted is True
        assert transport.cancel_called is False
        assert transport.sent_messages == ["initial prompt"]
        assert tailer._active_turn_id == "turn-old"
        assert tailer._run_epoch == epoch_before
        # Steer-First: a rejected injection leaves the durable transcript empty.
        assert await _drain(queue) == []
    finally:
        tailer.unsubscribe(queue)
        await tailer.stop()


@pytest.mark.asyncio
async def test_inject_parks_when_provider_cannot_steer_or_a_question_is_open() -> None:
    session = _make_session()
    transport = _SteerTransport(session, steerable=False)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        store=AgentStreamStore(session.workspace_id, session.id),
        native_transport=_as_provider_session(transport),
    )
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("initial prompt", [], client_turn_id="turn-old")
        await _drain(queue)
        with pytest.raises(NativeSteerUnavailable):
            await tailer.send_message(
                "background result",
                [],
                client_turn_id="hub-message-3",
                delivery="inject",
                turn_metadata={"origin": "hub_message"},
            )
        assert transport.cancel_called is False
        assert transport.steered_texts == []
        assert await _drain(queue) == []

        # A steerable transport still never injects while a question/approval
        # card is open: the card owns the next input slot.
        steerable = _SteerTransport(session)
        steerable._turn_in_flight = True
        tailer._native_transport = _as_provider_session(steerable)  # type: ignore[assignment]
        from claude_hub.services.agent_stream.runtime.values import _PendingApproval

        tailer._pending_approvals["call-open"] = _PendingApproval(
            call_id="call-open", turn_id="turn-old", run_epoch=tailer._run_epoch
        )
        with pytest.raises(NativeSteerUnavailable):
            await tailer.send_message(
                "background result",
                [],
                client_turn_id="hub-message-4",
                delivery="inject",
                turn_metadata={"origin": "hub_message"},
            )
        assert steerable.cancel_called is False
        assert steerable.steered_texts == []
    finally:
        tailer.unsubscribe(queue)
        await tailer.stop()


@pytest.mark.asyncio
async def test_inbox_reopens_the_fence_on_authoritative_rejection_then_hands_off(
    tmp_path: Path,
) -> None:
    delivered: List[Any] = []
    reject = True

    async def submit(item: Any, before_delivery: Any) -> None:
        before_delivery()
        if reject:
            raise InboxError(409, "Waiting for the current Chat turn", unaccepted=True)
        delivered.append(item)

    async def evidence(item: Any) -> Any:
        from claude_hub.services.chat_message_inbox import InboxEvidence

        return InboxEvidence("live")

    inbox = ChatMessageInbox(
        tmp_path / "chat_messages.json", lambda tab: InboxTarget("inc"), submit, evidence
    )
    receipt = await inbox.enqueue_subagent_result(
        "tab",
        subagent_id="sa-1",
        subagent_name="reviewer",
        turn_id="turn-1",
        source_tab_id="child",
        call_id="subagent-result:sa-1:turn-1",
        message="answer",
        label="Sub-agent result: reviewer",
        status="completed",
        provider="codex",
        model="gpt-5",
        summary="Looks good",
    )
    item = inbox.messages[receipt.message_id]
    assert receipt.kind == "subagent_result"
    assert receipt.subagent_id == "sa-1"
    assert receipt.subagent_name == "reviewer"
    assert item.turn_metadata["hub_message"]["subagent_results"][0]["summary"] == "Looks good"

    await inbox.pump("tab")
    assert item.state == "waiting"
    assert item.submission_started is False, "an unwritten rejection reopens the fence"

    reject = False
    inbox.note_runtime_ready("tab")
    await inbox.pump("tab")
    assert len(delivered) == 1
    assert inbox.messages[receipt.message_id].state == "accepted"

    # Replaying the same call_id never creates a second delivery.
    replay = await inbox.enqueue_subagent_result(
        "tab",
        subagent_id="sa-1",
        subagent_name="reviewer",
        turn_id="turn-1",
        source_tab_id="child",
        call_id="subagent-result:sa-1:turn-1",
        message="answer",
        label="Sub-agent result: reviewer",
    )
    assert replay.message_id == receipt.message_id
    await inbox.pump("tab")
    assert len(delivered) == 1

    with pytest.raises(InboxError) as conflict:
        await inbox.enqueue_subagent_result(
            "tab",
            subagent_id="sa-1",
            subagent_name="reviewer",
            turn_id="turn-1",
            source_tab_id="child",
            call_id="subagent-result:sa-1:turn-1",
            message="different answer",
            label="Sub-agent result: reviewer",
        )
    assert conflict.value.status == 409


@pytest.mark.asyncio
async def test_queued_result_is_not_replayed_after_an_uncertain_write(tmp_path: Path) -> None:
    delivered: List[Any] = []

    async def submit(item: Any, before_delivery: Any) -> None:
        before_delivery()
        raise RuntimeError("provider ack lost")

    async def evidence(item: Any) -> Any:
        from claude_hub.services.chat_message_inbox import InboxEvidence

        return InboxEvidence("live")

    inbox = ChatMessageInbox(
        tmp_path / "chat_messages.json", lambda tab: InboxTarget("inc"), submit, evidence
    )
    receipt = await inbox.enqueue_subagent_result(
        "tab",
        subagent_id="sa-2",
        subagent_name="builder",
        turn_id="turn-2",
        source_tab_id=None,
        call_id="subagent-result:sa-2:turn-2",
        message="answer",
        label="Sub-agent result: builder",
    )
    await inbox.pump("tab")
    assert inbox.messages[receipt.message_id].state == "uncertain"
    assert not delivered
    await inbox.pump("tab")
    assert inbox.messages[receipt.message_id].state == "uncertain", "never auto-replay"


@pytest.mark.asyncio
async def test_runtime_ready_listener_fires_when_a_turn_guard_is_released() -> None:
    from claude_hub.services.agent_stream.native import CodexNativeSession

    session = _make_session()
    transport = CodexNativeSession(session)
    calls: List[str] = []
    transport._turn_in_flight = True
    transport._turn_guard_release_listener = lambda: calls.append("ready")
    transport._end_turn()
    assert calls == ["ready"]
    assert transport.turn_in_flight is False


def test_injected_boundary_names_the_continuation_turn() -> None:
    """An external waiter follows a background-result boundary instead of aborting."""
    from datetime import datetime, timezone

    from claude_hub.api.routes.agent_stream.dispatch import injected_continuation_turn_id
    from claude_hub.models import AgentStreamEvent

    def completed(payload: Dict[str, Any], turn_id: str = "turn-old") -> AgentStreamEvent:
        return AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-t",
            tab_id="t",
            agent_type=AgentType.MASO,
            turn_id=turn_id,
            type=AgentStreamEventType.TURN_COMPLETED,
            payload=payload,
            created_at=datetime.now(timezone.utc),
        )

    assert (
        injected_continuation_turn_id(
            completed(
                {
                    "status": "cancelled",
                    "steered": True,
                    "injected": True,
                    "superseded_by_turn_id": "hub-message-2",
                }
            )
        )
        == "hub-message-2"
    )
    # A user steer keeps its existing terminal behaviour for external waiters.
    assert (
        injected_continuation_turn_id(completed({"status": "cancelled", "steered": True})) is None
    )
    assert injected_continuation_turn_id(completed({"status": "completed"})) is None
    assert (
        injected_continuation_turn_id(
            completed(
                {
                    "status": "cancelled",
                    "steered": True,
                    "injected": True,
                    "superseded_by_turn_id": " ",
                }
            )
        )
        is None
    )
