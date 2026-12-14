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
        self.steer_error: Optional[BaseException] = None
        self.steer_error_uncertain = False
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
        if self.steer_error is not None:
            if self.steer_error_uncertain:
                self._submission_delivery_uncertain = True
            raise self.steer_error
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


class _PumpHarness:
    """Inbox harness whose submit call returns once the provider accepted it."""

    def __init__(self, path: Path) -> None:
        self.target_value = InboxTarget("inc-1", "conversation-1")
        self.calls: List[str] = []
        self.inbox = ChatMessageInbox(path, self.target, self.submit, self.evidence)

    def target(self, tab: str) -> InboxTarget:
        return self.target_value

    async def evidence(self, item: Any) -> Any:
        from claude_hub.services.chat_message_inbox import InboxEvidence

        return InboxEvidence("live")

    async def submit(self, item: Any, before: Any) -> None:
        self.calls.append(item.call_id)
        before()

    async def child(self, call: str) -> Any:
        return await self.inbox.enqueue_subagent_result(
            "tab",
            subagent_id=f"sub-{call}",
            subagent_name=f"child-{call}",
            turn_id=f"turn-{call}",
            source_tab_id="tab-parent",
            call_id=call,
            message=f"[Hub Sub-agent Result]\n{call}",
            label=call,
        )

    async def message(self, call: str) -> Any:
        from claude_hub.models.chat_message import ChatMessageCreate

        return await self.inbox.enqueue(
            "tab", "actor", "actor", ChatMessageCreate(message=call, call_id=call)
        )


@pytest.mark.asyncio
async def test_second_child_result_joins_the_accepted_turn(tmp_path: Path) -> None:
    harness = _PumpHarness(tmp_path / "inbox.json")
    first = await harness.child("call-a")
    await harness.inbox.pump("tab")
    assert harness.calls == ["call-a"]
    assert harness.inbox.messages[first.message_id].state == "accepted"

    # The first child is still inside the live turn. A second finished child
    # must be able to attempt the same in-place join instead of sitting queued.
    second = await harness.child("call-b")
    await harness.inbox.pump("tab")
    assert harness.calls == ["call-a", "call-b"]
    assert harness.inbox.messages[second.message_id].state == "accepted"


@pytest.mark.asyncio
async def test_ordinary_message_waits_behind_the_accepted_turn(tmp_path: Path) -> None:
    harness = _PumpHarness(tmp_path / "inbox.json")
    await harness.message("call-1")
    await harness.inbox.pump("tab")
    await harness.message("call-2")
    await harness.inbox.pump("tab")
    # Strict serialization for ordinary messages: only a background child may
    # join an accepted turn.
    assert harness.calls == ["call-1"]


def _goal_stub(**overrides: Any) -> Any:
    from types import SimpleNamespace

    values: Dict[str, Any] = {
        "status": SimpleNamespace(value="active"),
        "dispatch_state": SimpleNamespace(value="dispatched"),
        "current_turn_id": "turn-goal",
        "strict_review_in_progress": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _tailer_stub(**overrides: Any) -> Any:
    from types import SimpleNamespace

    values: Dict[str, Any] = {
        "_active_turn_metadata": {
            "origin": "goal",
            "protocol": "goal-continuation-v1",
        },
        "_active_turn_id": "turn-goal",
        "_goal_protocol_turn": True,
        "can_inject_active_turn_in_place": lambda: True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_goal_turn_injection_only_for_the_live_readwrite_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from claude_hub.api import agent_stream as stream_module
    from claude_hub.api.routes.agent_stream import messages as messages_module

    def _manager_for(tailer: Any) -> Any:
        return SimpleNamespace(get_tailer=lambda session_id: tailer)

    session = SimpleNamespace(id="sess-goal")
    tailer = _tailer_stub()
    monkeypatch.setattr(stream_module, "_get_tab_tailer_manager", lambda: _manager_for(tailer))
    assert messages_module._goal_turn_allows_injection(_goal_stub(), session) is True

    cases: List[Any] = [
        _goal_stub(strict_review_in_progress=True),
        _goal_stub(status=SimpleNamespace(value="blocked")),
        _goal_stub(dispatch_state=SimpleNamespace(value="pending")),
        _goal_stub(current_turn_id="turn-other"),
    ]
    for goal in cases:
        assert messages_module._goal_turn_allows_injection(goal, session) is False

    monkeypatch.setattr(
        stream_module,
        "_get_tab_tailer_manager",
        lambda: _manager_for(
            _tailer_stub(
                _active_turn_metadata={
                    "origin": "goal",
                    "protocol": "goal-continuation-v1",
                    "skip_subagent_results": True,
                }
            )
        ),
    )
    assert messages_module._goal_turn_allows_injection(_goal_stub(), session) is False

    monkeypatch.setattr(
        stream_module,
        "_get_tab_tailer_manager",
        lambda: _manager_for(_tailer_stub(can_inject_active_turn_in_place=lambda: False)),
    )
    assert messages_module._goal_turn_allows_injection(_goal_stub(), session) is False

    # A coalesced second result sees a turn whose metadata was replaced by the
    # first injected envelope. The tailer's protocol quarantine still proves
    # this is the same Goal continuation, so the result is not rejected for a
    # "missing" protocol marker.
    monkeypatch.setattr(
        stream_module,
        "_get_tab_tailer_manager",
        lambda: _manager_for(
            _tailer_stub(
                _active_turn_metadata={
                    "origin": "hub_message",
                    "hub_message": {"subagent_results": [{"subagent_id": "sa-1"}]},
                }
            )
        ),
    )
    assert messages_module._goal_turn_allows_injection(_goal_stub(), session) is True

    monkeypatch.setattr(
        stream_module,
        "_get_tab_tailer_manager",
        lambda: _manager_for(_tailer_stub(_goal_protocol_turn=False)),
    )
    assert messages_module._goal_turn_allows_injection(_goal_stub(), session) is False


class _GoalStore:
    def __init__(self, goal: Any) -> None:
        self.goal = goal

    def get(self, goal_id: str) -> Any:
        return self.goal

    def put(self, goal: Any) -> Any:
        self.goal = goal
        return goal

    def current_for_tab(self, tab_id: str) -> Any:
        return self.goal


def _controller_stub(goal: Any) -> Any:
    from types import SimpleNamespace

    from claude_hub.services.goal_run.controller import GoalRunController

    async def _refresh(tab_id: str) -> Any:
        return (False, None)

    controller: Any = GoalRunController.__new__(GoalRunController)
    controller.store = _GoalStore(goal)
    controller.native = SimpleNamespace(refresh=_refresh)
    controller._locks = {}
    controller._mutation_locks = {}
    controller._acceptances = {}
    controller._strict_review_tasks = {}
    controller._strict_review_runners = {}
    controller._review_steer_images = {}
    controller._injected_continuations = {}
    controller.dispatch = lambda prepared, prompt: prepared.pending_step_id
    return controller


@pytest.mark.asyncio
async def test_goal_dispatch_follows_an_continuation_injected_mid_flight() -> None:
    from claude_hub.models.goal_run import GoalDispatchState, GoalRun

    goal = GoalRun(tab_id="tab-goal", objective="finish the migration")
    goal.dispatch_state = GoalDispatchState.PENDING
    goal.pending_step_id = "step-1"
    goal.current_turn_id = "step-1"
    goal.plan_turn_id = "step-1"
    controller = _controller_stub(goal)

    # The child result joined the live turn while the dispatch was still
    # awaiting provider acceptance: the Goal already moved to the continuation.
    controller._injected_continuations["step-1"] = "hub-message-1"
    goal.pending_step_id = "hub-message-1"
    goal.current_turn_id = "hub-message-1"

    prepared = goal.model_copy(deep=True)
    prepared.pending_step_id = "step-1"
    prepared.current_turn_id = "step-1"
    result = await controller._dispatch_prepared(prepared)

    assert result.dispatch_state == GoalDispatchState.DISPATCHED
    assert result.current_turn_id == "hub-message-1"
    assert result.pending_step_id == "hub-message-1"
    assert "step-1" not in controller._injected_continuations


@pytest.mark.asyncio
async def test_goal_follow_helper_advances_ids_and_remembers_the_mapping() -> None:
    from claude_hub.models.goal_run import GoalRun

    goal = GoalRun(tab_id="tab-goal", objective="finish the migration")
    goal.current_turn_id = "turn-goal"
    goal.pending_step_id = "turn-goal"
    goal.plan_turn_id = "turn-goal"
    controller = _controller_stub(goal)

    assert controller._follow_injected_turn_boundary(goal, "turn-goal", "hub-message-1") is True
    assert goal.current_turn_id == "hub-message-1"
    assert goal.pending_step_id == "hub-message-1"
    assert goal.plan_turn_id == "hub-message-1"
    assert controller._injected_continuations == {"turn-goal": "hub-message-1"}

    other = GoalRun(tab_id="tab-goal", objective="finish the migration")
    other.current_turn_id = "turn-different"
    assert controller._follow_injected_turn_boundary(other, "turn-goal", "hub-message-2") is False


@pytest.mark.asyncio
async def test_pre_write_provider_failure_reopens_instead_of_stranding_uncertain() -> None:
    session = _make_session()
    transport = _SteerTransport(session)
    # The real MASO transport carries a quarantine slot; give the fake one so
    # the admission bookkeeping actually writes it.
    transport._quarantined_turn_id = None  # type: ignore[attr-defined]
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
        quarantined_before = transport._quarantined_turn_id  # type: ignore[attr-defined]
        assert quarantined_before == "turn-old"
        # The provider turn ends between the readiness probe and the write.
        transport.steer_error = RuntimeError("turn was cancelled before message delivery")
        with pytest.raises(NativeSteerUnavailable) as exc:
            await tailer.send_message(
                "background result",
                [],
                client_turn_id="hub-message-9",
                delivery="inject",
                turn_metadata={"origin": "hub_message"},
            )
        assert exc.value.authoritative_unaccepted is True
        # A never-written turn must not replace the live turn's quarantine id.
        assert transport._quarantined_turn_id == quarantined_before  # type: ignore[attr-defined]
        assert transport.cancel_called is False
        assert await _drain(queue) == []
    finally:
        tailer.unsubscribe(queue)
        await tailer.stop()


@pytest.mark.asyncio
async def test_uncertain_injection_keeps_the_at_most_once_fence() -> None:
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
        transport.steer_error = RuntimeError("lost provider ack")
        transport.steer_error_uncertain = True
        with pytest.raises(RuntimeError) as exc:
            await tailer.send_message(
                "background result",
                [],
                client_turn_id="hub-message-10",
                delivery="inject",
                turn_metadata={"origin": "hub_message"},
            )
        # A write that may have reached the provider is never replayed.
        assert not isinstance(exc.value, NativeSteerUnavailable)
        assert transport.cancel_called is False
    finally:
        tailer.unsubscribe(queue)
        await tailer.stop()


@pytest.mark.asyncio
async def test_claude_native_injection_keeps_carried_interrupted_turns() -> None:
    from claude_hub.services.agent_stream.interrupted_turn import InterruptedTurnContext

    session = _make_session()
    transport = _SteerTransport(session)
    transport.adapter_id = "claude-native"  # type: ignore[attr-defined]
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        store=AgentStreamStore(session.workspace_id, session.id),
        native_transport=_as_provider_session(transport),
    )
    carried = InterruptedTurnContext(turn_id="turn-earlier", user_text="earlier work")
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("initial prompt", [], client_turn_id="turn-old")
        await _drain(queue)
        # The live turn already carries an interrupted-turn context that the
        # provider may still need to replay.
        tailer._active_turn_carried_interrupted_turns = [carried]
        await tailer.send_message(
            "[Hub Sub-agent Result]\nanswer",
            [],
            client_turn_id="hub-message-11",
            delivery="inject",
            turn_metadata={"origin": "hub_message"},
        )
        assert carried in tailer._active_turn_carried_interrupted_turns
        assert tailer._goal_protocol_turn is False
    finally:
        tailer.unsubscribe(queue)
        await tailer.stop()


@pytest.mark.asyncio
async def test_injection_preserves_the_goal_protocol_quarantine() -> None:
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
        await tailer.send_message(
            "goal continuation",
            [],
            client_turn_id="turn-goal",
            turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
        )
        await _drain(queue)
        assert tailer._goal_protocol_turn is True
        sanitizer = tailer._goal_protocol_sanitizer
        assert sanitizer is not None

        await tailer.send_message(
            "[Hub Sub-agent Result]\nanswer",
            [],
            client_turn_id="hub-message-12",
            delivery="inject",
            turn_metadata={"origin": "hub_message", "hub_message": {"message_id": "m12"}},
        )
        # The injected result continues the Goal turn: its protocol tags must
        # stay quarantined on the continuation.
        assert tailer._goal_protocol_turn is True
        assert tailer._goal_protocol_sanitizer is sanitizer
    finally:
        tailer.unsubscribe(queue)
        await tailer.stop()


async def test_external_waiter_follows_the_injected_continuation_turn() -> None:
    """The dispatch waiter must adopt the continuation id, not the superseded one.

    A background child result injected into a live turn closes that turn with
    ``status=cancelled, steered, injected`` and names its successor. The
    activity-aware deadline added turn-id filtering and live-turn probes, so the
    waiter has to move every id it tracks: the continuation's own events must
    still be accepted, and cancellation/progress must target the id the provider
    is actually running instead of the superseded one.
    """
    from types import SimpleNamespace

    from claude_hub.api.routes.agent_stream.dispatch import dispatch_tab_chat_and_wait
    from claude_hub.models.agent_stream import AgentStreamEvent
    from claude_hub.services.subagent_timeout import TurnDeadlineController

    queue: asyncio.Queue[AgentStreamEvent] = asyncio.Queue()
    probed: List[Optional[str]] = []
    cancelled: List[Optional[str]] = []
    sequence = [0]
    session = SimpleNamespace(id="session-inject-1")

    def completed(turn_id: str, payload: Dict[str, Any]) -> AgentStreamEvent:
        sequence[0] += 1
        return AgentStreamEvent(
            stream_sequence=sequence[0],
            session_id="session-inject-1",
            tab_id="tab-inject-1",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id=turn_id,
            created_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
            payload=payload,
        )

    class _Manager:
        async def subscribe_completion(self, _session: Any) -> Any:
            return queue

        def unsubscribe_completion(self, _session_id: str, _queue: Any) -> None:
            return None

        def turn_progress_snapshot(self, _session: Any, turn_id: Optional[str]) -> Any:
            probed.append(turn_id)
            return None

        async def cancel_turn(
            self, _session: Any, *, expected_turn_id: Optional[str] = None
        ) -> None:
            cancelled.append(expected_turn_id)

        async def retire_external_turn(
            self, _session: Any, *, expected_turn_id: Optional[str]
        ) -> Any:
            cancelled.append(expected_turn_id)
            raise AssertionError("the waiter must not retire a live continuation")

    manager = _Manager()

    async def dispatch_input(_tab_id: str, request: Any, **_options: Any) -> str:
        return request.client_turn_id or "t-inject"

    bindings = SimpleNamespace(
        terminal_tab_session_or_404=lambda _tab_id: session,
        get_tab_tailer_manager=lambda: manager,
        dispatch_tab_stream_input=dispatch_input,
        external_shutdown_cancel_timeout_seconds=lambda: 1.0,
    )

    waiter = asyncio.create_task(
        dispatch_tab_chat_and_wait(
            "tab-inject-1",
            "background work please",
            "t-inject",
            cast(Any, bindings),
            prefer_final_text=True,
            deadline_controller=TurnDeadlineController(600.0),
        )
    )
    # The child result joins the turn in place: the boundary names "cont-inject".
    await queue.put(
        completed(
            "t-inject",
            {
                "status": "cancelled",
                "steered": True,
                "injected": True,
                "superseded_by_turn_id": "cont-inject",
            },
        )
    )
    await queue.put(
        completed(
            "cont-inject",
            {
                "status": "completed",
                "assistant_text": "work finished after the injected child result",
                "final_text": "work finished after the injected child result",
            },
        )
    )

    assert await asyncio.wait_for(waiter, timeout=5) == (
        "work finished after the injected child result"
    )
    # Progress was probed under the continuation id, and nothing was cancelled.
    assert "cont-inject" in probed
    assert probed[-1] == "cont-inject"
    assert cancelled == []
