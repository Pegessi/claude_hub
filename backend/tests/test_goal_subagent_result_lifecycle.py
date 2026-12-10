"""Goal x background sub-agent result: ownership, lifecycle and protocol edges.

Contract under test:

* A live Goal continuation accepts a finished child result in place. The result
  never cancels, supersedes or pauses the Goal, and a coalesced second result
  keeps joining the same continuation even though the first injected envelope
  replaced the turn metadata.
* A Goal with no turn lane never deadlocks the result behind 409 ownership. A
  provider-native Goal (which the Hub never dispatches) admits the result as its
  own background turn; a between-turn Hub Goal parks until its own continuation
  starts, then absorbs it. Only states a result must not bypass (plan approval,
  strict review, provider stop, an open question) keep the handoff.
* Delivery never becomes a user steer: no ``delivery="steer"``, no Goal cancel
  and no Goal state rewrite on the delivery path.
"""

from __future__ import annotations

import importlib
import weakref
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, Mock

import pytest

import claude_hub.services.agent_stream.tailer as tailer_module
import claude_hub.services.subagents as subagents_module
from claude_hub.api import agent_stream as stream
from claude_hub.api.routes.agent_stream import messages
from claude_hub.models import AgentStreamEvent, AgentStreamEventType, AgentType
from claude_hub.services import goal_run
from claude_hub.services.agent_stream.runtime.values import NativeSteerUnavailable
from claude_hub.services.chat_message_inbox import (
    ChatMessageInbox,
    InboxError,
    InboxEvidence,
    InboxTarget,
)
from tests.test_subagent_result_injection import _isolated_tailer_globals  # noqa: F401
from tests.test_subagent_result_injection import (
    _as_provider_session,
    _drain,
    _make_session,
    _SteerTransport,
)


def _status(value: str) -> SimpleNamespace:
    return SimpleNamespace(value=value)


def _goal(
    *,
    status: str = "active",
    dispatch: str = "dispatched",
    owner: str = "hub_managed",
    current_turn_id: str | None = "turn-goal",
    **overrides: Any,
) -> Any:
    values: dict[str, Any] = {
        "status": _status(status),
        "dispatch_state": _status(dispatch),
        "execution_owner": owner,
        "current_turn_id": current_turn_id,
        "strict_review_in_progress": False,
        "strict_review": False,
        "plan_first": False,
        "plan_pending": False,
        "plan": None,
        "plan_answered": False,
        "provider_stop_pending": False,
        "resume_after_turn": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _tailer(
    *,
    protocol_turn: bool = True,
    active_turn_id: str | None = "turn-goal",
    metadata: dict[str, Any] | None = None,
    injectable: bool = True,
) -> Any:
    return SimpleNamespace(
        _goal_protocol_turn=protocol_turn,
        _active_turn_id=active_turn_id,
        _active_turn_metadata=(
            {"origin": "goal", "protocol": "goal-continuation-v1"} if metadata is None else metadata
        ),
        can_inject_active_turn_in_place=lambda: injectable,
    )


@pytest.fixture
def tailer_manager(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Install a manager whose tailer each test sets with ``use_tailer``."""
    holder: dict[str, Any] = {"tailer": None}

    def _get_tailer(session_id: str) -> Any:
        return holder["tailer"]

    monkeypatch.setattr(
        stream, "_get_tab_tailer_manager", lambda: SimpleNamespace(get_tailer=_get_tailer)
    )

    def use_tailer(tailer: Any) -> None:
        holder["tailer"] = tailer

    return use_tailer


SESSION = SimpleNamespace(id="sess-goal")


def test_hub_goal_live_continuation_absorbs_result(tailer_manager: Any) -> None:
    tailer_manager(_tailer())
    goal = _goal()
    assert messages._background_result_goal_block(goal, SESSION, live_turn=True) is None
    assert messages._joins_live_goal_turn(goal, SESSION) is True


def test_between_turn_hub_goal_parks_then_joins_its_continuation(tailer_manager: Any) -> None:
    # The controller has a dispatch prepared but the provider turn is not live.
    tailer_manager(_tailer(protocol_turn=False, active_turn_id=None))
    goal = _goal(dispatch="pending", current_turn_id="turn-goal")
    blocked = messages._background_result_goal_block(goal, SESSION, live_turn=False)
    assert isinstance(blocked, InboxError) and blocked.status == 409
    assert "continuation" in blocked.detail

    # The continuation starts: the same result now joins it instead of waiting.
    tailer_manager(_tailer())
    goal = _goal(dispatch="dispatched", current_turn_id="turn-goal")
    assert messages._background_result_goal_block(goal, SESSION, live_turn=True) is None
    assert messages._joins_live_goal_turn(goal, SESSION) is True


def test_idle_hub_goal_without_a_turn_lane_admits_a_background_turn(
    tailer_manager: Any,
) -> None:
    tailer_manager(_tailer(protocol_turn=False, active_turn_id=None))
    for status in ("active", "blocked"):
        goal = _goal(status=status, dispatch="idle", current_turn_id=None)
        assert messages._background_result_goal_block(goal, SESSION, live_turn=False) is None
        # It runs as its own background turn, never as a Goal join: it cannot
        # collide with a dispatch, resume the Goal or answer a user decision.
        assert messages._joins_live_goal_turn(goal, SESSION) is False


def test_deferred_hub_goal_resume_parks_the_result(tailer_manager: Any) -> None:
    tailer_manager(_tailer(protocol_turn=False, active_turn_id=None))
    # resume_after_turn means the Goal dispatches its own continuation when the
    # current turn ends; a standalone result turn would collide with it.
    goal = _goal(status="active", dispatch="idle", resume_after_turn=True)
    for live_turn in (False, True):
        blocked = messages._background_result_goal_block(goal, SESSION, live_turn=live_turn)
        assert isinstance(blocked, InboxError) and blocked.status == 409
        assert "continuation" in blocked.detail


def test_paused_hub_goal_releases_the_tab(tailer_manager: Any) -> None:
    # A paused plan-first Goal must not deadlock a result on plan approval, and
    # it must still allow an in-place join of a live user turn.
    tailer_manager(_tailer(protocol_turn=False, active_turn_id=None))
    paused = _goal(
        status="paused",
        dispatch="idle",
        current_turn_id=None,
        plan_first=True,
        plan_pending=True,
    )
    for live_turn in (False, True):
        assert messages._background_result_goal_block(paused, SESSION, live_turn=live_turn) is None
    # An uncertain dispatch still owns the tab until it is reconciled.
    uncertain = _goal(status="paused", dispatch="uncertain", current_turn_id="turn-goal")
    blocked = messages._background_result_goal_block(uncertain, SESSION, live_turn=False)
    assert isinstance(blocked, InboxError) and blocked.status == 409


def test_steered_plan_only_and_recovery_turns_keep_their_protocol(
    tailer_manager: Any,
) -> None:
    # A steered plan/recovery turn carries the turn kind but no skip flag.
    for kind in ("plan_only", "signal_recovery"):
        tailer_manager(
            _tailer(
                metadata={
                    "origin": "goal",
                    "protocol": "goal-continuation-v1",
                    "goal_turn_kind": kind,
                }
            )
        )
        assert messages._goal_turn_allows_injection(_goal(), SESSION) is False
    tailer_manager(_tailer())
    assert messages._goal_turn_allows_injection(_goal(), SESSION) is True


def test_hub_goal_gates_a_result_must_not_bypass(tailer_manager: Any) -> None:
    tailer_manager(_tailer(protocol_turn=False, active_turn_id=None))
    cases: List[tuple[Any, str]] = [
        (
            _goal(
                status="blocked",
                dispatch="idle",
                current_turn_id=None,
                plan_first=True,
                plan_pending=True,
            ),
            "plan approval",
        ),
        (
            _goal(
                status="blocked",
                dispatch="idle",
                current_turn_id=None,
                plan_first=True,
                plan_answered=False,
                plan={"summary": "planned"},
            ),
            "plan approval",
        ),
        (
            _goal(status="blocked", dispatch="idle", current_turn_id=None, strict_review=True),
            "review decision",
        ),
        (
            _goal(
                status="active",
                dispatch="dispatched",
                strict_review_in_progress=True,
            ),
            "strict Goal review",
        ),
    ]
    for goal, reason in cases:
        blocked = messages._background_result_goal_block(goal, SESSION, live_turn=False)
        assert isinstance(blocked, InboxError) and blocked.status == 409
        assert reason in blocked.detail

    # An ordinary user turn is live while the Goal waits to resume: the result
    # waits for the Goal's own lane instead of competing with that turn.
    blocked = messages._background_result_goal_block(
        _goal(status="active", dispatch="idle", current_turn_id=None), SESSION, live_turn=True
    )
    assert isinstance(blocked, InboxError) and blocked.status == 409


def test_provider_native_goal_never_deadlocks_a_result(tailer_manager: Any) -> None:
    # No Hub turn lane: the result runs as its own turn (provider keeps the Goal).
    tailer_manager(_tailer(protocol_turn=False, active_turn_id=None, injectable=False))
    goal = _goal(owner="provider_native", dispatch="idle", current_turn_id=None)
    assert messages._background_result_goal_block(goal, SESSION, live_turn=False) is None
    assert messages._joins_live_goal_turn(goal, SESSION) is False

    # Live provider Goal turn: the result joins it in place.
    tailer_manager(_tailer(protocol_turn=False))
    goal = _goal(owner="provider_native", dispatch="idle", current_turn_id="turn-goal")
    assert messages._background_result_goal_block(goal, SESSION, live_turn=True) is None
    assert messages._joins_live_goal_turn(goal, SESSION) is True

    # A live turn that cannot take a lossless injection always parks.
    tailer_manager(_tailer(protocol_turn=False, injectable=False))
    blocked = messages._background_result_goal_block(goal, SESSION, live_turn=True)
    assert isinstance(blocked, InboxError) and blocked.status == 409

    # A provider stop in flight and a provider-owned blocked decision park.
    tailer_manager(_tailer(protocol_turn=False, active_turn_id=None))
    for goal, reason in (
        (
            _goal(owner="provider_native", dispatch="uncertain", provider_stop_pending=True),
            "stop",
        ),
        (_goal(owner="provider_native", status="blocked", dispatch="idle"), "provider Goal"),
    ):
        blocked = messages._background_result_goal_block(goal, SESSION, live_turn=False)
        assert isinstance(blocked, InboxError) and blocked.status == 409
        assert reason in blocked.detail

    # Pause and provider limits release the tab exactly as they do for ordinary
    # messages; only the provider's own blocked decision holds the result.
    for released in ("paused", "usageLimited", "budgetLimited"):
        goal = _goal(
            owner="provider_native",
            status=released,
            dispatch="idle",
            current_turn_id=None,
        )
        assert messages._background_result_goal_block(goal, SESSION, live_turn=False) is None


def test_coalesced_result_joins_after_the_first_injection_replaced_metadata(
    tailer_manager: Any,
) -> None:
    tailer_manager(
        _tailer(
            metadata={
                "origin": "hub_message",
                "hub_message": {"subagent_results": [{"subagent_id": "sa-1"}]},
            }
        )
    )
    goal = _goal()
    assert messages._goal_turn_allows_injection(goal, SESSION) is True

    # ... but only while the tailer still reports a Goal continuation.
    tailer_manager(_tailer(protocol_turn=False))
    assert messages._goal_turn_allows_injection(goal, SESSION) is False


# --------------------------------------------------------------------------
# `_submit`: the merged inbox admission.
# --------------------------------------------------------------------------


class _SubmitHarness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.manager = SimpleNamespace(
            turn_in_flight=AsyncMock(return_value=False),
            can_steer_active_turn_in_place=Mock(return_value=True),
            send_message=AsyncMock(),
            get_tailer=Mock(return_value=None),
        )
        self.controller = SimpleNamespace(refresh_current=AsyncMock(return_value=None))
        self.inbox = ChatMessageInbox(
            tmp_path / "inbox.json",
            lambda tab_id: InboxTarget("inc"),
            AsyncMock(),
            AsyncMock(return_value=InboxEvidence("absent")),
        )
        monkeypatch.setattr(messages, "_inbox", self.inbox)
        monkeypatch.setattr(messages, "_target", lambda tab_id: InboxTarget("inc"))
        monkeypatch.setattr(messages, "ensure_chat_runtime", AsyncMock(return_value=True))
        monkeypatch.setattr(stream, "_terminal_tab_session_or_404", lambda tab_id: SESSION)
        monkeypatch.setattr(stream, "_get_tab_tailer_manager", lambda: self.manager)
        monkeypatch.setattr(goal_run, "get_goal_manager", lambda: self.controller)

    def use_goal(self, goal: Any) -> None:
        self.controller.refresh_current.return_value = goal

    def use_tailer(self, tailer: Any) -> None:
        self.manager.get_tailer.return_value = tailer
        self.manager.send_message.side_effect = None

        async def _send(session: Any, text: str, images: Any, turn_id: str, **kwargs: Any) -> None:
            if kwargs.get("before_send") is not None:
                await kwargs["before_send"]()
            if kwargs.get("before_delivery") is not None:
                kwargs["before_delivery"]()

        self.manager.send_message.side_effect = _send

    async def submit(self, *, call_id: str = "c1") -> None:
        row = await self.inbox.enqueue_subagent_result(
            "t",
            subagent_id="sa-1",
            subagent_name="child",
            turn_id="sub-1",
            source_tab_id=None,
            call_id=call_id,
            message="[Hub Sub-Agent Result]\nanswer",
            label="Sub-agent result",
        )
        await messages._submit(self.inbox.messages[row.message_id], lambda: None)

    def sent(self) -> Any:
        return self.manager.send_message.await_args


@pytest.fixture
def submit_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _SubmitHarness:
    return _SubmitHarness(monkeypatch, tmp_path)


async def test_submit_admits_provider_native_result_as_a_background_turn(
    submit_harness: _SubmitHarness,
) -> None:
    submit_harness.use_goal(_goal(owner="provider_native", dispatch="idle", current_turn_id=None))
    submit_harness.use_tailer(_tailer(protocol_turn=False, active_turn_id=None, injectable=False))
    await submit_harness.submit()

    call = submit_harness.sent()
    assert call.kwargs["delivery"] == "inject"
    metadata = call.kwargs["turn_metadata"]
    assert metadata["origin"] == "hub_message"
    assert metadata["hub_message"]["subagent_results"][0]["subagent_id"] == "sa-1"
    assert "goal_join" not in metadata
    # A provider-native Goal has no Hub protocol, so no protocol reminder leaks in.
    assert "<goal-status>" not in call.args[1]


async def test_submit_marks_goal_join_for_a_live_hub_continuation(
    submit_harness: _SubmitHarness,
) -> None:
    submit_harness.use_goal(_goal())
    submit_harness.use_tailer(_tailer())
    submit_harness.manager.turn_in_flight.return_value = True
    await submit_harness.submit()

    call = submit_harness.sent()
    assert call.kwargs["delivery"] == "inject"
    assert call.kwargs["turn_metadata"]["goal_join"] is True
    # The provider prompt keeps the Goal protocol contract for this turn.
    assert "<goal-status>" in call.args[1]
    assert "active Goal continuation is still running" in call.args[1]


async def test_submit_parks_a_native_result_while_the_goal_turn_cannot_join(
    submit_harness: _SubmitHarness,
) -> None:
    submit_harness.use_goal(_goal(owner="provider_native", dispatch="idle"))
    submit_harness.use_tailer(_tailer(protocol_turn=False, injectable=False))
    submit_harness.manager.turn_in_flight.return_value = True
    submit_harness.manager.can_steer_active_turn_in_place.return_value = True

    with pytest.raises(InboxError) as exc:
        await submit_harness.submit()
    assert exc.value.status == 409
    submit_harness.manager.send_message.assert_not_awaited()


async def test_submit_delivers_for_a_paused_plan_first_hub_goal(
    submit_harness: _SubmitHarness,
) -> None:
    submit_harness.use_goal(
        _goal(
            status="paused",
            dispatch="idle",
            current_turn_id=None,
            plan_first=True,
            plan_pending=True,
        )
    )
    submit_harness.use_tailer(_tailer(protocol_turn=False, active_turn_id=None, injectable=False))
    await submit_harness.submit()

    call = submit_harness.sent()
    assert call.kwargs["delivery"] == "inject"
    assert "goal_join" not in call.kwargs["turn_metadata"]
    assert "<goal-status>" not in call.args[1]


async def test_submit_parks_a_deferred_hub_goal_resume(
    submit_harness: _SubmitHarness,
) -> None:
    submit_harness.use_goal(_goal(status="active", dispatch="idle", resume_after_turn=True))
    submit_harness.use_tailer(_tailer(protocol_turn=False, active_turn_id=None, injectable=False))
    with pytest.raises(InboxError) as exc:
        await submit_harness.submit()
    assert exc.value.status == 409
    assert "continuation" in exc.value.detail
    submit_harness.manager.send_message.assert_not_awaited()


async def test_submit_never_delivers_a_goal_result_as_a_user_steer(
    submit_harness: _SubmitHarness,
) -> None:
    submit_harness.use_goal(_goal(owner="provider_native", dispatch="idle"))
    submit_harness.use_tailer(_tailer(protocol_turn=False, active_turn_id=None, injectable=False))
    await submit_harness.submit()
    assert submit_harness.sent().kwargs.get("delivery") != "steer"


# --------------------------------------------------------------------------
# Runtime: a Goal join must park, never start a competing turn.
# --------------------------------------------------------------------------


async def test_goal_join_parks_when_the_turn_ends_before_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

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
    await tailer.subscribe()
    try:
        # No provider turn is in flight: a plain inject would open a new turn,
        # which would collide with the Goal's own next dispatch.
        with pytest.raises(NativeSteerUnavailable) as exc:
            await tailer.send_message(
                "[Hub Sub-agent Result]\nanswer",
                [],
                client_turn_id="hub-message-1",
                delivery="inject",
                turn_metadata={"origin": "hub_message", "goal_join": True},
            )
        assert exc.value.authoritative_unaccepted is True
        assert transport.sent_messages == []
        assert transport.steered_texts == []
    finally:
        await tailer.stop()


async def test_goal_join_still_joins_a_live_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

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
        await tailer.send_message("goal continuation", [], client_turn_id="turn-goal")
        await _drain(queue)
        await tailer.send_message(
            "[Hub Sub-agent Result]\nanswer",
            [],
            client_turn_id="hub-message-1",
            delivery="inject",
            turn_metadata={"origin": "hub_message", "goal_join": True},
        )
        assert transport.steered_texts == ["[Hub Sub-agent Result]\nanswer"]
        assert transport.sent_messages == ["goal continuation"]
        assert transport.cancel_called is False
    finally:
        tailer.unsubscribe(queue)
        await tailer.stop()


# --------------------------------------------------------------------------
# Completion observer: a Goal turn start wakes parked background results.
# --------------------------------------------------------------------------


def _event(kind: AgentStreamEventType, tab_id: str = "t") -> AgentStreamEvent:
    from datetime import datetime, timezone

    return AgentStreamEvent(
        stream_sequence=0,
        created_at=datetime.now(timezone.utc),
        session_id=f"terminal-tab-{tab_id}",
        tab_id=tab_id,
        agent_type=AgentType.CODEX,
        type=kind,
        turn_id="turn-goal",
        run_epoch=1,
        payload={"status": "running"},
    )


async def test_goal_turn_start_wakes_parked_background_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox = SimpleNamespace(note_runtime_ready=Mock())
    monkeypatch.setattr(messages, "_inbox", inbox)
    monkeypatch.setattr(
        goal_run,
        "get_goal_manager",
        lambda: SimpleNamespace(refresh_current=AsyncMock(), on_turn_completed=AsyncMock()),
    )

    monkeypatch.setattr(messages, "observe_completion", AsyncMock())
    monkeypatch.setattr(stream.workspace_manager, "on_scheduled_chat_turn_completed", AsyncMock())

    await stream._notify_goal_turn_completed(_event(AgentStreamEventType.TURN_STARTED))
    inbox.note_runtime_ready.assert_called_once_with("t")

    inbox.note_runtime_ready.reset_mock()
    await stream._notify_goal_turn_completed(_event(AgentStreamEventType.TURN_COMPLETED))
    inbox.note_runtime_ready.assert_not_called()
