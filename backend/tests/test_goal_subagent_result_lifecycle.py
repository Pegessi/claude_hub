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
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, Mock

import pytest

import claude_hub.services.agent_stream.tailer as tailer_module
import claude_hub.services.subagents as subagents_module
from claude_hub.api import agent_stream as stream
from claude_hub.api.routes.agent_stream import messages
from claude_hub.models import (
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
    GoalBlockedReason,
    GoalDispatchState,
    GoalRunCreate,
    GoalRunStatus,
)
from claude_hub.services import goal_run
from claude_hub.services.agent_stream.runtime.values import NativeSteerUnavailable
from claude_hub.services.chat_message_inbox import (
    ChatMessageInbox,
    InboxError,
    InboxEvidence,
    InboxTarget,
)
from claude_hub.services.goal_run import GoalRunController, GoalRunStore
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
        "blocked_reason": None,
        "status_message": None,
        "dispatch_state": _status(dispatch),
        "execution_owner": owner,
        "current_turn_id": current_turn_id,
        "strict_review_in_progress": False,
        "strict_review": False,
        "strict_review_rounds": 0,
        "strict_review_max_rounds": 3,
        "strict_review_push_branch": False,
        "strict_review_push_attempts": 0,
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
        stream,
        "_get_tab_tailer_manager",
        lambda: SimpleNamespace(get_tailer=_get_tailer),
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


def test_between_turn_hub_goal_parks_then_joins_its_continuation(
    tailer_manager: Any,
) -> None:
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
            _goal(
                status="blocked",
                blocked_reason=GoalBlockedReason.PLAN_APPROVAL,
                dispatch="idle",
                current_turn_id=None,
                plan_first=True,
                plan_pending=False,
                plan=None,
            ),
            "plan approval",
        ),
        (
            _goal(
                status="blocked",
                blocked_reason=GoalBlockedReason.STRICT_REVIEW,
                dispatch="idle",
                current_turn_id=None,
                strict_review=True,
            ),
            "review decision",
        ),
        (
            _goal(
                status="blocked",
                blocked_reason=GoalBlockedReason.STRICT_REVIEW_PUSH,
                dispatch="idle",
                current_turn_id=None,
                strict_review=True,
                strict_review_push_branch=True,
            ),
            "branch push decision",
        ),
        # Legacy snapshots without blocked_reason still park when evidence shows
        # a genuine strict-review or branch-push decision block.
        (
            _goal(
                status="blocked",
                blocked_reason=None,
                dispatch="idle",
                current_turn_id=None,
                strict_review=True,
                status_message="Strict cross-review reached max rounds (3/3)",
            ),
            "review decision",
        ),
        (
            _goal(
                status="blocked",
                blocked_reason=None,
                dispatch="idle",
                current_turn_id=None,
                strict_review=True,
                strict_review_rounds=3,
                strict_review_max_rounds=3,
            ),
            "review decision",
        ),
        (
            _goal(
                status="blocked",
                blocked_reason=None,
                dispatch="idle",
                current_turn_id=None,
                strict_review=True,
                status_message="Automatic branch push could not verify git push",
            ),
            "branch push decision",
        ),
        (
            _goal(
                status="blocked",
                blocked_reason=None,
                dispatch="idle",
                current_turn_id=None,
                strict_review=True,
                strict_review_push_branch=True,
                strict_review_push_attempts=5,
            ),
            "branch push decision",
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
        _goal(status="active", dispatch="idle", current_turn_id=None),
        SESSION,
        live_turn=True,
    )
    assert isinstance(blocked, InboxError) and blocked.status == 409


def test_strict_review_non_review_blocked_admits_subagent_result(
    tailer_manager: Any,
) -> None:
    """Enabling strict_review must not turn non-review blocked states into 409 deadlocks."""
    tailer_manager(_tailer(protocol_turn=False, active_turn_id=None))
    # Explicit non-review blocked reasons all admit delivery when no turn owns the tab.
    for reason in (
        GoalBlockedReason.WORKER,
        GoalBlockedReason.NEEDS_INPUT,
        GoalBlockedReason.WAITING_SUBAGENTS,
        GoalBlockedReason.SIGNAL_RECOVERY,
    ):
        goal = _goal(
            status="blocked",
            blocked_reason=reason,
            dispatch="idle",
            current_turn_id=None,
            strict_review=True,
            strict_review_rounds=0,
        )
        assert messages._background_result_goal_block(goal, SESSION, live_turn=False) is None

    # Legacy snapshot (blocked_reason=None, strict_review=True, rounds=0): matches
    # the real incident (tab a5a117e0 / Goal 81df1005) where the worker paused
    # waiting on 3 background sub-agents before any strict review ran.
    legacy_non_review = _goal(
        status="blocked",
        blocked_reason=None,
        dispatch="idle",
        current_turn_id=None,
        strict_review=True,
        strict_review_rounds=0,
        strict_review_max_rounds=3,
        status_message="Waiting for 3 background sub-agents to finish analysis",
    )
    assert (
        messages._background_result_goal_block(legacy_non_review, SESSION, live_turn=False) is None
    )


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
            _goal(
                owner="provider_native",
                dispatch="uncertain",
                provider_stop_pending=True,
            ),
            "stop",
        ),
        (
            _goal(owner="provider_native", status="blocked", dispatch="idle"),
            "provider Goal",
        ),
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


async def test_goal_join_still_joins_a_live_turn(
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


# --------------------------------------------------------------------------
# Blocked reason classification, WAITING_SUBAGENTS auto-resume & wakeup hooks.
# --------------------------------------------------------------------------


async def test_goal_controller_blocked_reason_classification_and_clear(
    tmp_path: Path,
) -> None:
    """Every BLOCKED transition records an explicit reason, cleared on leaving BLOCKED."""
    dispatched: list[str] = []

    async def fake_dispatch(goal: Any, prompt: str) -> str:
        dispatched.append(prompt)
        return goal.pending_step_id or f"turn-{len(dispatched)}"

    store = GoalRunStore(tmp_path / "goals.json")
    controller = GoalRunController(store=store, dispatch=fake_dispatch)

    # 1. Worker explicitly declares waiting_subagents -> WAITING_SUBAGENTS.
    goal = await controller.create_and_start(
        "tab-1",
        GoalRunCreate(
            objective="Analyze 3 traces",
            strict_review=True,
            client_request_id="req-start-1",
        ),
    )
    assert goal.current_turn_id is not None
    blocked1 = await controller.on_turn_completed(
        "tab-1",
        goal.current_turn_id,
        "completed",
        'Dispatched 3 sub-agents.\n<goal-status state="waiting_subagents">Waiting on 3 sub-agents</goal-status>',
    )
    assert blocked1 is not None
    assert blocked1.status == GoalRunStatus.BLOCKED
    assert blocked1.blocked_reason == GoalBlockedReason.WAITING_SUBAGENTS

    # Leaving BLOCKED via pause clears blocked_reason in store.put().
    paused = await controller.pause(blocked1.id, client_request_id="req-pause-1")
    assert paused.status == GoalRunStatus.PAUSED
    assert paused.blocked_reason is None
    await controller.clear(blocked1.id, client_request_id="req-clear-1")

    # 2. Worker explicitly emits blocked -> WORKER (never silently reclassified).
    goal2 = await controller.create_and_start(
        "tab-1",
        GoalRunCreate(
            objective="Fix bug",
            strict_review=True,
            client_request_id="req-start-2",
        ),
    )
    assert goal2.current_turn_id is not None
    blocked2 = await controller.on_turn_completed(
        "tab-1",
        goal2.current_turn_id,
        "completed",
        'Cannot reach host.\n<goal-status state="blocked">SSH unreachable</goal-status>',
    )
    assert blocked2 is not None
    assert blocked2.status == GoalRunStatus.BLOCKED
    assert blocked2.blocked_reason == GoalBlockedReason.WORKER
    await controller.clear(blocked2.id, client_request_id="req-clear-2")

    # 3. Worker asks user for input -> NEEDS_INPUT.
    goal3 = await controller.create_and_start(
        "tab-1",
        GoalRunCreate(
            objective="Confirm spec",
            strict_review=True,
            client_request_id="req-start-3",
        ),
    )
    assert goal3.current_turn_id is not None
    blocked3 = await controller.on_turn_completed(
        "tab-1",
        goal3.current_turn_id,
        "completed",
        'Which cluster?\n<goal-status state="needs_input">Need cluster choice</goal-status>',
    )
    assert blocked3 is not None
    assert blocked3.status == GoalRunStatus.BLOCKED
    assert blocked3.blocked_reason == GoalBlockedReason.NEEDS_INPUT
    await controller.clear(blocked3.id, client_request_id="req-clear-3")

    # 4. Plan-first turn ending with needs_input -> PLAN_APPROVAL (even without <goal-plan>).
    goal4 = await controller.create_and_start(
        "tab-1",
        GoalRunCreate(
            objective="Plan refactor",
            plan_first=True,
            client_request_id="req-start-4",
        ),
    )
    assert goal4.current_turn_id is not None
    blocked4 = await controller.on_turn_completed(
        "tab-1",
        goal4.current_turn_id,
        "completed",
        'Here is my prose plan.\n<goal-status state="needs_input">Please approve</goal-status>',
    )
    assert blocked4 is not None
    assert blocked4.status == GoalRunStatus.BLOCKED
    assert blocked4.blocked_reason == GoalBlockedReason.PLAN_APPROVAL
    await controller.clear(blocked4.id, client_request_id="req-clear-4")

    # 5. Missing trailing protocol signal after recovery retry -> SIGNAL_RECOVERY.
    goal5 = await controller.create_and_start(
        "tab-1",
        GoalRunCreate(
            objective="Recover protocol",
            strict_review=True,
            client_request_id="req-start-5",
        ),
    )
    assert goal5.current_turn_id is not None
    # First missing signal triggers signal-recovery continuation.
    recovered5 = await controller.on_turn_completed(
        "tab-1", goal5.current_turn_id, "completed", "No signal here"
    )
    assert recovered5 is not None and recovered5.current_turn_id is not None
    # Second missing signal parks as BLOCKED(SIGNAL_RECOVERY).
    blocked5 = await controller.on_turn_completed(
        "tab-1", recovered5.current_turn_id, "completed", "Still no signal"
    )
    assert blocked5 is not None
    assert blocked5.status == GoalRunStatus.BLOCKED
    assert blocked5.blocked_reason == GoalBlockedReason.SIGNAL_RECOVERY
    await controller.clear(blocked5.id, client_request_id="req-clear-5")

    # 6. Strict review max rounds reached -> STRICT_REVIEW.
    goal6 = await controller.create_and_start(
        "tab-1",
        GoalRunCreate(
            objective="Ship strict",
            strict_review=True,
            client_request_id="req-start-6",
        ),
    )
    stored6 = store.get(goal6.id)
    stored6.strict_review_rounds = stored6.strict_review_max_rounds
    store.put(stored6)
    assert goal6.current_turn_id is not None
    blocked6 = await controller.on_turn_completed(
        "tab-1",
        goal6.current_turn_id,
        "completed",
        'Done.\n<goal-status state="complete">Ready</goal-status>',
    )
    assert blocked6 is not None
    assert blocked6.status == GoalRunStatus.BLOCKED
    assert blocked6.blocked_reason == GoalBlockedReason.STRICT_REVIEW


async def test_submit_auto_resumes_waiting_subagents_strict_goal_and_preserves_review_cycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A strict Goal parked on WAITING_SUBAGENTS auto-resumes cleanly on sub-agent completion."""
    store = GoalRunStore(tmp_path / "goals.json")
    sent_prompts: list[tuple[str, dict[str, Any]]] = []

    inbox = ChatMessageInbox(
        tmp_path / "inbox.json",
        lambda tab_id: InboxTarget("inc"),
        AsyncMock(),
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    monkeypatch.setattr(messages, "_inbox", inbox)
    monkeypatch.setattr(messages, "_target", lambda tab_id: InboxTarget("inc"))
    monkeypatch.setattr(messages, "ensure_chat_runtime", AsyncMock(return_value=True))
    monkeypatch.setattr(stream, "_terminal_tab_session_or_404", lambda tab_id: SESSION)

    manager = SimpleNamespace(
        turn_in_flight=AsyncMock(return_value=False),
        can_steer_active_turn_in_place=Mock(return_value=False),
        send_message=AsyncMock(),
        get_tailer=Mock(return_value=_tailer(protocol_turn=False, active_turn_id=None)),
    )
    monkeypatch.setattr(stream, "_get_tab_tailer_manager", lambda: manager)

    from claude_hub.services.subagent_parent_notify import (
        complete_steered_subagent_notifications,
        current_subagent_goal_handoff,
        peek_subagent_context_for_steer,
    )

    async def fake_dispatch(goal: Any, prompt: str) -> str:
        handoff = current_subagent_goal_handoff()
        effective_prompt = prompt
        turn_id = goal.pending_step_id or f"turn-goal-{len(sent_prompts) + 1}"
        if handoff is not None:
            context = peek_subagent_context_for_steer(
                goal.tab_id,
                include_dispatching_message_id=handoff.message_id,
            )
            if context is not None:
                context_text, message_ids = context
                effective_prompt = f"{prompt}\n\n{context_text}"
                if handoff.before_delivery is not None:
                    handoff.before_delivery()
                await complete_steered_subagent_notifications(
                    goal.tab_id,
                    message_ids,
                )
        sent_prompts.append(
            (effective_prompt, {"handoff": handoff is not None, "turn_id": turn_id})
        )
        return turn_id

    controller = GoalRunController(store=store, dispatch=fake_dispatch)
    monkeypatch.setattr(goal_run, "get_goal_manager", lambda: controller)

    # Start strict Goal, advance review cycle/rounds to confirm auto-resume preserves them.
    goal = await controller.create_and_start(
        "t",
        GoalRunCreate(
            objective="Audit 3 jobs",
            strict_review=True,
            client_request_id="req-start",
        ),
    )
    stored = store.get(goal.id)
    stored.strict_review_cycle = 2
    stored.strict_review_rounds = 1
    store.put(stored)
    assert goal.current_turn_id is not None

    blocked = await controller.on_turn_completed(
        "t",
        goal.current_turn_id,
        "completed",
        'Waiting on sub-agents.\n<goal-status state="waiting_subagents">Waiting on sub-agents</goal-status>',
    )
    assert blocked is not None
    assert blocked.status == GoalRunStatus.BLOCKED
    assert blocked.blocked_reason == GoalBlockedReason.WAITING_SUBAGENTS

    # Enqueue sub-agent result and simulate ChatMessageInbox's dispatching state.
    row = await inbox.enqueue_subagent_result(
        "t",
        subagent_id="sa-1",
        subagent_name="trace-reader",
        turn_id="sub-1",
        source_tab_id=None,
        call_id="c-sub-1",
        message="[Hub Sub-Agent Result]\nFound the deadlock.",
        label="Sub-agent result",
    )
    envelope = inbox.messages[row.message_id]
    envelope.state = "dispatching"
    before_delivery_called = False

    def _before_delivery() -> None:
        nonlocal before_delivery_called
        before_delivery_called = True
        envelope.submission_started = True

    await messages._submit(envelope, _before_delivery)

    # Verify Goal auto-resumed into ACTIVE(DISPATCHED) reusing the envelope's turn_id
    # and preserving strict_review_cycle/rounds.
    resumed = store.get(goal.id)
    assert resumed.status == GoalRunStatus.ACTIVE
    assert resumed.blocked_reason is None
    assert resumed.dispatch_state == GoalDispatchState.DISPATCHED
    assert resumed.current_turn_id == envelope.turn_id
    assert resumed.strict_review_cycle == 2
    assert resumed.strict_review_rounds == 1

    # Verify handoff completed cleanly without sending a duplicate standalone turn.
    assert before_delivery_called is True
    assert envelope.state == "completed"
    assert len(sent_prompts) == 2
    resumed_prompt, meta = sent_prompts[1]
    assert meta["handoff"] is True
    assert "<goal-status" in resumed_prompt
    assert "Found the deadlock." in resumed_prompt
    manager.send_message.assert_not_awaited()


async def test_resume_for_subagent_pre_write_failure_rolls_back_cleanly(
    tmp_path: Path,
) -> None:
    """A pre-write unaccepted error during auto-resume rolls back to WAITING_SUBAGENTS."""
    fail_next = {"value": False}
    dispatch_count = {"n": 0}

    async def flaky_dispatch(goal: Any, prompt: str) -> str:
        dispatch_count["n"] += 1
        if fail_next["value"]:
            raise InboxError(409, "Waiting for the current Chat turn", unaccepted=True)
        return f"turn-{dispatch_count['n']}"

    store = GoalRunStore(tmp_path / "goals.json")
    controller = GoalRunController(store=store, dispatch=flaky_dispatch)
    goal = await controller.create_and_start(
        "t",
        GoalRunCreate(
            objective="Wait for worker",
            strict_review=True,
            client_request_id="req-start",
        ),
    )
    blocked = await controller.on_turn_completed(
        "t",
        "turn-1",
        "completed",
        '<goal-status state="waiting_subagents">Waiting on sub-agent</goal-status>',
    )
    assert blocked is not None
    assert blocked.blocked_reason == GoalBlockedReason.WAITING_SUBAGENTS

    fail_next["value"] = True
    with pytest.raises(InboxError) as exc:
        await controller.resume_for_subagent(goal.id, handoff_message_id="msg-1")
    assert exc.value.unaccepted is True

    rolled_back = store.get(goal.id)
    assert rolled_back.status == GoalRunStatus.BLOCKED
    assert rolled_back.blocked_reason == GoalBlockedReason.WAITING_SUBAGENTS
    assert rolled_back.dispatch_state == GoalDispatchState.IDLE
    assert rolled_back.current_turn_id is None
    assert rolled_back.pending_step_id is None


async def test_submit_distinguishes_strict_worker_blocked_from_review_blocked(
    submit_harness: _SubmitHarness,
) -> None:
    submit_harness.use_tailer(_tailer(protocol_turn=False, active_turn_id=None, injectable=False))

    # Non-review blocked with strict_review=True delivers an independent turn.
    submit_harness.use_goal(
        _goal(
            status="blocked",
            blocked_reason=GoalBlockedReason.WORKER,
            dispatch="idle",
            current_turn_id=None,
            strict_review=True,
        )
    )
    await submit_harness.submit(call_id="c-worker")
    call = submit_harness.sent()
    assert call.kwargs["delivery"] == "inject"
    assert "goal_join" not in call.kwargs["turn_metadata"]
    assert "<goal-status>" not in call.args[1]

    # Genuine strict_review blocked parks with 409 review decision.
    submit_harness.manager.send_message.reset_mock()
    submit_harness.use_goal(
        _goal(
            status="blocked",
            blocked_reason=GoalBlockedReason.STRICT_REVIEW,
            dispatch="idle",
            current_turn_id=None,
            strict_review=True,
        )
    )
    with pytest.raises(InboxError) as exc:
        await submit_harness.submit(call_id="c-review")
    assert exc.value.status == 409
    assert "review decision" in exc.value.detail
    submit_harness.manager.send_message.assert_not_awaited()

    # Genuine strict_review_push blocked parks with 409 branch push decision.
    submit_harness.use_goal(
        _goal(
            status="blocked",
            blocked_reason=GoalBlockedReason.STRICT_REVIEW_PUSH,
            dispatch="idle",
            current_turn_id=None,
            strict_review=True,
            strict_review_push_branch=True,
        )
    )
    with pytest.raises(InboxError) as push_exc:
        await submit_harness.submit(call_id="c-push")
    assert push_exc.value.status == 409
    assert "branch push decision" in push_exc.value.detail
    submit_harness.manager.send_message.assert_not_awaited()


async def test_goal_state_release_wakes_parked_inbox(
    tmp_path: Path,
) -> None:
    """Releasing Goal ownership notifies the inbox callback immediately."""
    woken_tabs: list[str] = []

    async def fake_dispatch(goal: Any, prompt: str) -> str:
        return "turn-1"

    store = GoalRunStore(tmp_path / "goals.json")
    controller = GoalRunController(store=store, dispatch=fake_dispatch)
    controller.set_on_tab_ready_callback(woken_tabs.append)

    goal = await controller.create_and_start(
        "tab-wake",
        GoalRunCreate(
            objective="Ship fix",
            strict_review=True,
            client_request_id="req-start",
        ),
    )
    # Active -> BLOCKED(WORKER) releases the tab -> wakes inbox.
    await controller.on_turn_completed(
        "tab-wake",
        "turn-1",
        "completed",
        '<goal-status state="blocked">Waiting on external job</goal-status>',
    )
    assert woken_tabs == ["tab-wake"]

    # Force STRICT_REVIEW block, then pause -> releases ownership -> wakes inbox.
    woken_tabs.clear()
    stored = store.get(goal.id)
    stored.blocked_reason = GoalBlockedReason.STRICT_REVIEW
    store.put(stored)
    await controller.pause(goal.id, client_request_id="req-pause")
    assert woken_tabs == ["tab-wake"]

    # Clear wakes inbox as well.
    woken_tabs.clear()
    await controller.clear(goal.id, client_request_id="req-clear")
    assert woken_tabs == ["tab-wake"]


def test_compact_structured_handoff_bounds_large_output_and_preserves_key_fields() -> None:
    """Large sub-agent raw output compacts into a structured handoff with on-demand pointer."""
    from claude_hub.models.schemas import AgentType
    from claude_hub.models.subagent import Subagent, SubagentTurn, SubagentTurnStatus
    from claude_hub.services.subagent_parent_notify import (
        PARENT_WAKEUP_RESULT_MAX_CHARS,
        format_coalesced_subagent_wakeup,
        format_parent_wakeup_message,
    )

    ts = datetime(2026, 12, 12, tzinfo=timezone.utc)

    def _mk(
        sid: str,
        name: str,
        text: str,
        *,
        status: SubagentTurnStatus = SubagentTurnStatus.COMPLETED,
        error: str | None = None,
    ) -> tuple[Subagent, SubagentTurn]:
        rec = Subagent(
            id=sid,
            name=name,
            agent_type=AgentType.CODEX,
            model="gpt-5.4",
            cwd="/tmp",
            created_at=ts,
            parent_tab_id="tab-1",
        )
        turn = SubagentTurn(
            turn_id=f"turn-{sid}",
            status=status,
            started_at=ts,
            timeout_seconds=120,
            final_text=text,
            error=error,
        )
        return rec, turn

    from claude_hub.services.agent_stream.providers.guidance import (
        SUBAGENT_HUB_RUNTIME_GUIDANCE,
    )

    assert "Handoff format:" in SUBAGENT_HUB_RUNTIME_GUIDANCE
    assert "conclusion" in SUBAGENT_HUB_RUNTIME_GUIDANCE.lower()
    assert len(SUBAGENT_HUB_RUNTIME_GUIDANCE.encode("utf-8")) <= 4200

    # Oversized reply triggers hard length circuit breaker and attaches the Full output pointer.
    oversized_text = (
        "Root cause identified in backend/claude_hub/api/routes/agent_stream/messages.py.\n\n"
        + ("verbose log line\n" * 400)
    )
    r1, t1 = _mk("sa-1", "backend-audit", oversized_text)
    single = format_parent_wakeup_message(r1, t1)
    assert len(single.encode("utf-8")) <= 16_000
    assert len(single) < PARENT_WAKEUP_RESULT_MAX_CHARS + 700
    assert "backend/claude_hub/api/routes/agent_stream/messages.py" in single
    assert "Conclusion:" not in single
    assert "Artifacts / evidence:" not in single
    assert "Full output: claude-hub agent result sa-1 turn-sa-1" in single
    assert "Treat this handoff as async evidence" in single

    # Within-budget reply passes through losslessly (preserving formatting/code with zero rewrite).
    short_reply = (
        "Aligned pill state in frontend/src/features/chat/StructuredPane.vue.\n"
        "```ts\nconst ok = true\n```\n"
        "- No regressions observed."
    )
    r2, t2 = _mk("sa-2", "frontend-audit", short_reply)
    single_short = format_parent_wakeup_message(r2, t2)
    assert short_reply in single_short
    assert "Conclusion:" not in single_short
    assert "Full output: claude-hub agent result sa-2 turn-sa-2" not in single_short
    r3, t3 = _mk(
        "sa-3",
        "db-scan",
        "",
        status=SubagentTurnStatus.TIMEOUT,
        error="Timed out after 120s scanning archive",
    )
    entries = [
        {
            "subagent_id": rec.id,
            "subagent_name": rec.name,
            "subagent_turn_id": turn.turn_id,
            "status": turn.status.value,
            "provider": rec.agent_type.value,
            "model": rec.model,
            "message": format_parent_wakeup_message(rec, turn),
        }
        for rec, turn in [(r1, t1), (r2, t2), (r3, t3)]
    ]
    combined, label = format_coalesced_subagent_wakeup(entries)
    assert label == "Sub-agent results (3): backend-audit, frontend-audit, db-scan"
    assert "[Hub Sub-agent Results (3)]" in combined
    assert "3 sub-agents finished — consolidated handoff:" in combined
    assert (
        "--- [1/3] sa-1 (backend-audit) | completed | codex/gpt-5.4 | turn turn-sa-1 ---"
        in combined
    )
    assert "--- [3/3] sa-3 (db-scan) | timeout | codex/gpt-5.4 | turn turn-sa-3 ---" in combined
    assert "Error: Timed out after 120s scanning archive" in combined
    assert "[Hub Sub-agent Result]" not in combined
    assert combined.count("Treat these handoffs as async evidence") == 1
    assert len(combined.encode("utf-8")) <= 16_000


async def test_inbox_pump_coalesces_consecutive_subagent_envelopes_and_repoints_tracking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Separate queued subagent_result envelopes merge into one delivery at pump time."""
    from claude_hub.models.chat_message import ChatMessageEnvelope
    from claude_hub.models.schemas import AgentType
    from claude_hub.models.subagent import Subagent, SubagentTurn, SubagentTurnStatus
    from claude_hub.services import subagents as subagents_module
    from claude_hub.services.chat_delivery_evidence import InboxEvidence

    ts = datetime(2026, 12, 12, tzinfo=timezone.utc)
    submitted: list[ChatMessageEnvelope] = []

    async def fake_submit(item: ChatMessageEnvelope, before_delivery: Callable[[], None]) -> None:
        before_delivery()
        submitted.append(item)

    async def fake_evidence(item: ChatMessageEnvelope) -> InboxEvidence:
        return InboxEvidence(state="completed")

    inbox = ChatMessageInbox(
        tmp_path / "inbox.json",
        lambda tab_id: InboxTarget(incarnation="inc-1", conversation_id="conv-1"),
        fake_submit,
        fake_evidence,
    )
    first = await inbox.enqueue_subagent_result(
        "tab-coalesce",
        subagent_id="sa-1",
        subagent_name="worker-1",
        turn_id="t-1",
        source_tab_id=None,
        call_id="c-1",
        message="[Hub Sub-agent Result]\nSubagent: sa-1\nName: worker-1\nTurn: t-1\nStatus: completed\n\nConclusion: First done\nFull output: claude-hub agent result sa-1 t-1",
        label="Sub-agent result: worker-1",
        status="completed",
    )
    # Simulate first envelope temporarily dispatching while second arrives, then
    # returning to waiting pre-write before both become ready to deliver.
    first_env = inbox.messages[first.message_id]
    first_env.state = "dispatching"
    second = await inbox.enqueue_subagent_result(
        "tab-coalesce",
        subagent_id="sa-2",
        subagent_name="worker-2",
        turn_id="t-2",
        source_tab_id=None,
        call_id="c-2",
        message="[Hub Sub-agent Result]\nSubagent: sa-2\nName: worker-2\nTurn: t-2\nStatus: completed\n\nConclusion: Second done\nFull output: claude-hub agent result sa-2 t-2",
        label="Sub-agent result: worker-2",
        status="completed",
    )
    assert second.message_id != first.message_id
    first_env.state = "waiting"

    # Attach fake subagent service tracking so we verify repointing before cancellation.
    rec1 = Subagent(
        id="sa-1",
        name="worker-1",
        agent_type=AgentType.CODEX,
        cwd="/tmp",
        created_at=ts,
        parent_tab_id="tab-coalesce",
        turns=[
            SubagentTurn(
                turn_id="t-1",
                status=SubagentTurnStatus.COMPLETED,
                started_at=ts,
                timeout_seconds=60,
                parent_notify_status="queued",
                parent_notify_message_id=first.message_id,
            )
        ],
    )
    rec2 = Subagent(
        id="sa-2",
        name="worker-2",
        agent_type=AgentType.CODEX,
        cwd="/tmp",
        created_at=ts,
        parent_tab_id="tab-coalesce",
        turns=[
            SubagentTurn(
                turn_id="t-2",
                status=SubagentTurnStatus.COMPLETED,
                started_at=ts,
                timeout_seconds=60,
                parent_notify_status="queued",
                parent_notify_message_id=second.message_id,
            )
        ],
    )
    fake_service = SimpleNamespace(_shutting_down=False, _subagents={"sa-1": rec1, "sa-2": rec2})
    monkeypatch.setattr(subagents_module, "_service", fake_service)

    await inbox.pump("tab-coalesce")

    assert len(submitted) == 1
    assert "[Hub Sub-agent Results (2)]" in submitted[0].message
    assert "First done" in submitted[0].message
    assert "Second done" in submitted[0].message
    assert inbox.messages[second.message_id].state == "cancelled"
    assert rec2.turns[0].parent_notify_message_id == first.message_id

    # Idempotent replay of the absorbed call_id resolves to the surviving batch receipt.
    replayed = await inbox.enqueue_subagent_result(
        "tab-coalesce",
        subagent_id="sa-2",
        subagent_name="worker-2",
        turn_id="t-2",
        source_tab_id=None,
        call_id="c-2",
        message="[Hub Sub-agent Result]\nSubagent: sa-2\nName: worker-2\nTurn: t-2\nStatus: completed\n\nConclusion: Second done\nFull output: claude-hub agent result sa-2 t-2",
        label="Sub-agent result: worker-2",
        status="completed",
    )
    assert replayed.message_id == first.message_id


async def test_inbox_adaptive_burst_coalesce_batches_concurrent_siblings_and_flushes_last(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Short burst window batches sibling completions without delaying standalone results."""
    import asyncio

    from claude_hub.models.chat_message import ChatMessageEnvelope
    from claude_hub.services.chat_delivery_evidence import InboxEvidence

    submitted: list[ChatMessageEnvelope] = []
    submitted_event = asyncio.Event()

    async def fake_submit(item: ChatMessageEnvelope, before_delivery: Callable[[], None]) -> None:
        before_delivery()
        submitted.append(item)
        submitted_event.set()

    async def fake_evidence(item: ChatMessageEnvelope) -> InboxEvidence:
        return InboxEvidence(state="completed")

    active_siblings: set[str] = {"sa-1", "sa-2"}
    monkeypatch.setattr(
        "claude_hub.services.subagent_parent_notify.has_other_active_subagents",
        lambda tab_id, *, exclude_subagent_ids=None: bool(
            active_siblings - (exclude_subagent_ids or set())
        ),
    )

    inbox = ChatMessageInbox(
        tmp_path / "inbox-burst.json",
        lambda tab_id: InboxTarget(incarnation="inc-1", conversation_id="conv-1"),
        fake_submit,
        fake_evidence,
    )
    inbox.subagent_coalesce_seconds = 0.4
    await inbox.start()
    try:
        # First sibling finishes while sa-2 is still active -> brief coalesce holds dispatch.
        active_siblings.discard("sa-1")
        await inbox.enqueue_subagent_result(
            "tab-burst",
            subagent_id="sa-1",
            subagent_name="w1",
            turn_id="t1",
            source_tab_id=None,
            call_id="cb-1",
            message="Conclusion: w1 ready",
            label="Sub-agent result: w1",
            status="completed",
        )
        await asyncio.sleep(0.05)
        assert submitted == []

        # Second (last) sibling finishes -> cancels timer and flushes ONE batch immediately.
        active_siblings.discard("sa-2")
        await inbox.enqueue_subagent_result(
            "tab-burst",
            subagent_id="sa-2",
            subagent_name="w2",
            turn_id="t2",
            source_tab_id=None,
            call_id="cb-2",
            message="Conclusion: w2 ready",
            label="Sub-agent result: w2",
            status="completed",
        )
        await asyncio.wait_for(submitted_event.wait(), timeout=0.25)
        assert len(submitted) == 1
        assert "[Hub Sub-agent Results (2)]" in submitted[0].message
        assert "w1 ready" in submitted[0].message
        assert "w2 ready" in submitted[0].message

        # Standalone result with no active sibling dispatches immediately (no 0.4s delay).
        submitted_event.clear()
        await inbox.enqueue_subagent_result(
            "tab-burst",
            subagent_id="sa-solo",
            subagent_name="solo",
            turn_id="t-solo",
            source_tab_id=None,
            call_id="cb-solo",
            message="Conclusion: solo done",
            label="Sub-agent result: solo",
            status="completed",
        )
        await asyncio.wait_for(submitted_event.wait(), timeout=0.15)
        assert len(submitted) == 2
        assert "solo done" in submitted[1].message
    finally:
        await inbox.stop()


def test_goal_and_runtime_guidance_align_on_async_structured_handoffs() -> None:
    """Guidance texts explain async coalesced handoffs and explicit waiting_subagents signal."""
    from claude_hub.models.goal_run import GoalRun
    from claude_hub.services.agent_stream.providers.guidance import HUB_RUNTIME_GUIDANCE
    from claude_hub.services.goal_run.prompts import build_continuation_prompt

    prompt = build_continuation_prompt(GoalRun(tab_id="tab", objective="Ship fix"))
    assert "purely asynchronous" in prompt
    assert "compact structured handoff" in prompt
    assert "claude-hub agent result <id> <turn_id>" in prompt
    assert 'state="waiting_subagents"' in prompt
    assert "Reserve `blocked` for external blockers" in prompt
    assert "compact structured handoffs" in HUB_RUNTIME_GUIDANCE


def test_coalesced_multibyte_wakeup_preserves_every_item_and_pointer_within_byte_budget() -> None:
    """Multi-byte batch coalescing enforces UTF-8 byte budgets per entry without dropping items."""
    from claude_hub.services.subagent_parent_notify import (
        _CLOSING_INSTRUCTION_BATCH,
        _WAKEUP_HARD_MAX_BYTES,
        format_coalesced_subagent_wakeup_bounded,
    )

    entries = [
        {
            "subagent_id": f"sa-zh-{idx}",
            "subagent_name": f"中文排查子代理-{idx}",
            "subagent_turn_id": f"turn-zh-{idx}",
            "status": "completed",
            "provider": "claude",
            "model": "opus",
            # Raw unstructured multi-byte output exceeding single-item share (~3.6 KB each).
            "message": f"第{idx}路任务分析完成：" + ("定位到锁顺序冲突与慢日志细节。" * 120),
        }
        for idx in range(1, 13)
    ]

    combined, label, included = format_coalesced_subagent_wakeup_bounded(entries)
    assert len(combined.encode("utf-8")) <= _WAKEUP_HARD_MAX_BYTES
    assert included == list(range(12))
    assert "[Hub Sub-agent Results (12)]" in combined
    assert combined.endswith(_CLOSING_INSTRUCTION_BATCH)
    assert "Sub-agent results (12):" in label
    for idx in range(1, 13):
        assert f"sa-zh-{idx}" in combined
        assert f"Full output: claude-hub agent result sa-zh-{idx} turn-zh-{idx}" in combined


async def test_coalesced_overflow_confirms_only_included_entries_and_leaves_rest_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When pending sub-agent batches exceed byte capacity, overflow stays queued and unconfirmed."""
    from claude_hub.services import subagent_parent_notify

    inbox = ChatMessageInbox(
        tmp_path / "inbox.json",
        lambda tab_id: InboxTarget("inc"),
        AsyncMock(),
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    monkeypatch.setattr(messages, "_inbox", inbox)
    # Tighten both coalescing and steer budgets to force deterministic multi-batch spillover.
    monkeypatch.setattr(subagent_parent_notify, "_WAKEUP_HARD_MAX_BYTES", 1_400)
    monkeypatch.setattr(subagent_parent_notify, "_WAKEUP_COALESCE_BUDGET_BYTES", 1_100)
    monkeypatch.setattr(
        subagent_parent_notify,
        "format_sibling_subagent_status",
        lambda tab_id, exclude_subagent_ids=None: "",
    )

    # Enqueue 8 multi-byte results; inbox must split across multiple queued envelopes instead of
    # cramming all 8 into one overflowing envelope.
    envelopes_by_sub: dict[str, str] = {}
    for idx in range(1, 9):
        receipt = await inbox.enqueue_subagent_result(
            "tab-overflow",
            subagent_id=f"sa-ov-{idx}",
            subagent_name=f"worker-{idx}",
            turn_id=f"t-ov-{idx}",
            source_tab_id=None,
            call_id=f"call-ov-{idx}",
            message=f"Conclusion: 第{idx}路结果已产出 " + ("证据详情" * 80),
            label=f"Sub-agent result: worker-{idx}",
            status="completed",
        )
        envelopes_by_sub[f"sa-ov-{idx}"] = receipt.message_id

    # Overflow created more than one queued envelope so later batches stay preserved.
    distinct_envelopes = set(envelopes_by_sub.values())
    assert len(distinct_envelopes) >= 2

    # Steer peek must stay within the hard byte cap and confirm ONLY entries actually included.
    context_text, confirmed_targets = subagent_parent_notify.peek_subagent_context_for_steer(
        "tab-overflow", user_steered=True
    )
    assert len(context_text.encode("utf-8")) <= 1_400
    assert 0 < len(confirmed_targets) < 8
    confirmed_ids = [sub_id for _, sub_id, _ in confirmed_targets if sub_id]
    unconfirmed_ids = [f"sa-ov-{idx}" for idx in range(1, 9) if f"sa-ov-{idx}" not in confirmed_ids]
    assert unconfirmed_ids
    for sub_id in confirmed_ids:
        suffix = sub_id.rsplit("-", 1)[-1]
        assert f"Full output: claude-hub agent result {sub_id} t-ov-{suffix}" in context_text
    for sub_id in unconfirmed_ids:
        assert sub_id not in context_text

    # Completing only the confirmed targets must leave unconfirmed sub-agent results queued.
    await subagent_parent_notify.complete_steered_subagent_notifications(
        "tab-overflow", confirmed_targets
    )
    remaining_sub_ids: list[str] = []
    for item in inbox.messages.values():
        if item.tab_id == "tab-overflow" and item.state in {"queued", "waiting"}:
            for entry in subagent_parent_notify.extract_subagent_envelope_entries(item):
                if entry.get("subagent_id"):
                    remaining_sub_ids.append(str(entry["subagent_id"]))
    assert set(remaining_sub_ids) == set(unconfirmed_ids)


async def test_external_blocked_goal_ignores_unrelated_pending_subagent_and_never_auto_resumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unrelated pending sub-agent on the tab cannot reclassify or auto-resume a blocked Goal."""
    from claude_hub.services.agent_stream.runtime.goal_protocol import (
        _GoalProtocolSanitizer,
    )

    # Verify streaming sanitizer strips the explicit waiting_subagents tag cleanly too.
    sanitizer = _GoalProtocolSanitizer(trailing_only=True)
    visible = sanitizer.feed(
        'Spawned helpers.\n<goal-status state="waiting_subagents">Waiting on helpers</goal-status>',
        final=True,
    )
    assert visible == "Spawned helpers.\n"

    store = GoalRunStore(tmp_path / "goals.json")
    dispatch_calls: list[str] = []

    async def fake_dispatch(goal: Any, prompt: str) -> str:
        dispatch_calls.append(prompt)
        return goal.pending_step_id or f"turn-{len(dispatch_calls)}"

    controller = GoalRunController(store=store, dispatch=fake_dispatch)
    monkeypatch.setattr(goal_run, "get_goal_manager", lambda: controller)

    inbox = ChatMessageInbox(
        tmp_path / "inbox.json",
        lambda tab_id: InboxTarget("inc"),
        AsyncMock(),
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    monkeypatch.setattr(messages, "_inbox", inbox)
    monkeypatch.setattr(messages, "_target", lambda tab_id: InboxTarget("inc"))
    monkeypatch.setattr(messages, "ensure_chat_runtime", AsyncMock(return_value=True))
    monkeypatch.setattr(stream, "_terminal_tab_session_or_404", lambda tab_id: SESSION)

    manager = SimpleNamespace(
        turn_in_flight=AsyncMock(return_value=False),
        can_steer_active_turn_in_place=Mock(return_value=False),
        send_message=AsyncMock(),
        get_tailer=Mock(return_value=_tailer(protocol_turn=False, active_turn_id=None)),
    )
    monkeypatch.setattr(stream, "_get_tab_tailer_manager", lambda: manager)

    # Start strict Goal while an unrelated sub-agent result is already queued on the same tab.
    goal = await controller.create_and_start(
        "t",
        GoalRunCreate(
            objective="Deploy staging patch",
            strict_review=True,
            client_request_id="req-ext-block",
        ),
    )
    unrelated = await inbox.enqueue_subagent_result(
        "t",
        subagent_id="sa-unrelated",
        subagent_name="docs-helper",
        turn_id="t-unrelated",
        source_tab_id=None,
        call_id="call-unrelated",
        message="Conclusion: Docs link checked",
        label="Sub-agent result: docs-helper",
        status="completed",
    )

    # Worker reports an EXTERNAL blocker -> must stay WORKER, NOT WAITING_SUBAGENTS.
    assert goal.current_turn_id is not None
    blocked = await controller.on_turn_completed(
        "t",
        goal.current_turn_id,
        "completed",
        'Staging DB is down.\n<goal-status state="blocked">Staging DB unreachable</goal-status>',
    )
    assert blocked is not None
    assert blocked.status == GoalRunStatus.BLOCKED
    assert blocked.blocked_reason == GoalBlockedReason.WORKER
    assert len(dispatch_calls) == 1

    # Unrelated sub-agent delivers asynchronously as a standalone turn, without deadlocking
    # and without auto-resuming the externally blocked Goal.
    envelope = inbox.messages[unrelated.message_id]
    envelope.state = "dispatching"
    await messages._submit(envelope, lambda: None)

    still_blocked = store.get(goal.id)
    assert still_blocked.status == GoalRunStatus.BLOCKED
    assert still_blocked.blocked_reason == GoalBlockedReason.WORKER
    assert still_blocked.status_message == "Staging DB unreachable"
    assert len(dispatch_calls) == 1
    manager.send_message.assert_awaited_once()
    assert manager.send_message.await_args is not None
    assert manager.send_message.await_args.kwargs["delivery"] == "inject"


async def test_auto_resume_persists_real_turn_id_before_write_and_recovers_after_interrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Auto-resume reuses the inbox turn_id as Goal step_id so crash recovery matches provider evidence."""

    store = GoalRunStore(tmp_path / "goals.json")
    inbox_path = tmp_path / "inbox.json"
    wire_turn_ids: list[str] = []
    persisted_turn_id_before_write: list[str] = []

    inbox = ChatMessageInbox(
        inbox_path,
        lambda tab_id: InboxTarget("inc"),
        AsyncMock(),
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    monkeypatch.setattr(messages, "_inbox", inbox)
    monkeypatch.setattr(messages, "_target", lambda tab_id: InboxTarget("inc"))
    monkeypatch.setattr(messages, "ensure_chat_runtime", AsyncMock(return_value=True))
    monkeypatch.setattr(stream, "_terminal_tab_session_or_404", lambda tab_id: SESSION)

    manager = SimpleNamespace(
        turn_in_flight=AsyncMock(return_value=False),
        can_steer_active_turn_in_place=Mock(return_value=False),
        send_message=AsyncMock(),
        get_tailer=Mock(return_value=_tailer(protocol_turn=False, active_turn_id=None)),
    )
    monkeypatch.setattr(stream, "_get_tab_tailer_manager", lambda: manager)

    from claude_hub.services.subagent_parent_notify import current_subagent_goal_handoff

    async def crashing_dispatch(goal: Any, prompt: str) -> str:
        handoff = current_subagent_goal_handoff()
        client_turn_id = goal.pending_step_id or "unexpected"
        if handoff is None:
            return client_turn_id
        # 1. Pre-write hook persists inbox envelope before provider write.
        assert handoff.before_delivery is not None
        handoff.before_delivery()
        disk_inbox = ChatMessageInbox(
            inbox_path,
            lambda tab_id: InboxTarget("inc"),
            AsyncMock(),
            AsyncMock(return_value=InboxEvidence("absent")),
        )
        saved = disk_inbox.messages[handoff.message_id]
        persisted_turn_id_before_write.append(saved.turn_id)
        assert saved.submission_started is True
        # 2. Provider receives client_turn_id on the wire, then process/transport fails before ack.
        wire_turn_ids.append(client_turn_id)
        raise RuntimeError("transport dropped after provider write")

    controller = GoalRunController(store=store, dispatch=crashing_dispatch)
    monkeypatch.setattr(goal_run, "get_goal_manager", lambda: controller)

    goal = await controller.create_and_start(
        "t",
        GoalRunCreate(
            objective="Merge child outputs",
            strict_review=True,
            client_request_id="req-crash-recovery",
        ),
    )
    assert goal.current_turn_id is not None
    blocked = await controller.on_turn_completed(
        "t",
        goal.current_turn_id,
        "completed",
        'Waiting on helper.\n<goal-status state="waiting_subagents">Waiting on helper</goal-status>',
    )
    assert blocked is not None
    assert blocked.blocked_reason == GoalBlockedReason.WAITING_SUBAGENTS

    receipt = await inbox.enqueue_subagent_result(
        "t",
        subagent_id="sa-crash",
        subagent_name="helper",
        turn_id="t-crash",
        source_tab_id=None,
        call_id="call-crash",
        message="Conclusion: Helper finished",
        label="Sub-agent result: helper",
        status="completed",
    )
    envelope = inbox.messages[receipt.message_id]
    envelope.state = "dispatching"
    inbox._save(dirty=(envelope.message_id,))

    # Submit hits post-write interruption -> raises 503 so inbox marks envelope uncertain.
    with pytest.raises(InboxError) as exc:
        await messages._submit(envelope, lambda: inbox._before_delivery(envelope.message_id))
    assert exc.value.status == 503

    # Verify the turn_id persisted BEFORE provider write matches the exact wire client_turn_id.
    assert len(wire_turn_ids) == 1
    assert persisted_turn_id_before_write == wire_turn_ids
    assert envelope.turn_id == wire_turn_ids[0]
    uncertain_goal = store.get(goal.id)
    assert uncertain_goal.status == GoalRunStatus.PAUSED
    assert uncertain_goal.dispatch_state == GoalDispatchState.UNCERTAIN
    assert uncertain_goal.pending_step_id == wire_turn_ids[0]

    # Persist uncertain state as pump() does, then reload inbox from disk and reconcile
    # against provider evidence keyed strictly by wire_turn_ids[0].
    inbox._change(
        envelope.message_id,
        "uncertain",
        "Submission may have reached provider; no automatic replay",
    )
    evidence_queries: list[str] = []

    async def provider_evidence(item: Any) -> InboxEvidence:
        evidence_queries.append(item.turn_id)
        if item.turn_id == wire_turn_ids[0]:
            return InboxEvidence("completed")
        return InboxEvidence("absent")

    restarted_inbox = ChatMessageInbox(
        inbox_path,
        lambda tab_id: InboxTarget("inc"),
        AsyncMock(),
        provider_evidence,
    )
    await restarted_inbox.reconcile(restarting=True)

    assert evidence_queries == [wire_turn_ids[0]]
    recovered = restarted_inbox.messages[receipt.message_id]
    assert recovered.state == "completed"
    assert not recovered.blocks_queue


async def test_ordinary_message_head_blocked_by_goal_ownership_yields_to_waking_subagent_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Head-of-line ordinary messages held by Goal ownership yield to a waking sub-agent result."""
    from claude_hub.models.chat_message import ChatMessageCreate
    from claude_hub.services.chat_message_inbox import GOAL_OWNERSHIP_WAITING_REASON

    store = GoalRunStore(tmp_path / "goals.json")
    dispatched_prompts: list[str] = []
    sent_messages: list[str] = []
    target_state: dict[str, str | None] = {"waiting_reason": None}

    async def fake_dispatch(goal: Any, prompt: str) -> str:
        dispatched_prompts.append(prompt)
        return goal.pending_step_id or f"goal-turn-{len(dispatched_prompts)}"

    controller = GoalRunController(store=store, dispatch=fake_dispatch)
    monkeypatch.setattr(goal_run, "get_goal_manager", lambda: controller)

    async def fake_send_message(
        session: Any,
        text: str,
        attachments: Any,
        turn_id: str,
        *,
        before_delivery: Any = None,
        **kwargs: Any,
    ) -> None:
        if before_delivery:
            before_delivery()
        sent_messages.append(text)

    manager = SimpleNamespace(
        turn_in_flight=AsyncMock(return_value=False),
        can_steer_active_turn_in_place=Mock(return_value=False),
        send_message=AsyncMock(side_effect=fake_send_message),
        get_tailer=Mock(return_value=_tailer(protocol_turn=False, active_turn_id=None)),
    )
    monkeypatch.setattr(stream, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(stream, "_terminal_tab_session_or_404", lambda tab_id: SESSION)
    monkeypatch.setattr(messages, "ensure_chat_runtime", AsyncMock(return_value=True))
    monkeypatch.setattr(
        messages,
        "_target",
        lambda tab_id: InboxTarget("inc", waiting_reason=target_state["waiting_reason"]),
    )

    inbox = ChatMessageInbox(
        tmp_path / "inbox.json",
        lambda tab_id: InboxTarget("inc", waiting_reason=target_state["waiting_reason"]),
        messages._submit,
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    inbox.subagent_coalesce_seconds = 0.0
    monkeypatch.setattr(messages, "_inbox", inbox)

    # 1. Goal starts and blocks explicitly on waiting_subagents.
    goal = await controller.create_and_start(
        "t",
        GoalRunCreate(
            objective="Wait on worker then finish",
            strict_review=True,
            client_request_id="req-hol-wake",
        ),
    )
    assert goal.current_turn_id is not None
    blocked = await controller.on_turn_completed(
        "t",
        goal.current_turn_id,
        "completed",
        'Waiting on helper.\n<goal-status state="waiting_subagents">Waiting</goal-status>',
    )
    assert blocked is not None
    assert blocked.blocked_reason == GoalBlockedReason.WAITING_SUBAGENTS

    # 2. Enqueue TWO ordinary messages BEFORE the waking sub-agent result.
    m1 = await inbox.enqueue(
        "t", "user-1", "User", ChatMessageCreate(message="First ordinary", call_id="m-1")
    )
    m2 = await inbox.enqueue(
        "t", "user-1", "User", ChatMessageCreate(message="Second ordinary", call_id="m-2")
    )
    sr = await inbox.enqueue_subagent_result(
        "t",
        subagent_id="sa-wake",
        subagent_name="helper",
        turn_id="t-wake",
        source_tab_id=None,
        call_id="call-wake",
        message="Helper finished cleanly.",
        label="Sub-agent result: helper",
        status="completed",
    )

    # 3. Transport hard gate (archived) must still block EVERY item including subagent_result.
    target_state["waiting_reason"] = "archived"
    await inbox.pump("t")
    assert inbox.messages[m1.message_id].state == "waiting"
    assert inbox.messages[m1.message_id].waiting_reason == "archived"
    assert inbox.messages[sr.message_id].state == "queued"
    assert len(dispatched_prompts) == 1

    # 4. Release transport gate: M1 hits Goal ownership, so pump selects SR behind it
    #    (never touching M2) and resumes the WAITING_SUBAGENTS Goal.
    target_state["waiting_reason"] = None
    await inbox.pump("t")
    assert inbox.messages[m1.message_id].state == "waiting"
    assert inbox.messages[m1.message_id].waiting_reason == GOAL_OWNERSHIP_WAITING_REASON
    assert inbox.messages[m2.message_id].state == "queued"
    assert inbox.messages[sr.message_id].state == "accepted"
    assert len(dispatched_prompts) == 2
    resumed = store.get(goal.id)
    assert resumed.status == GoalRunStatus.ACTIVE
    assert resumed.current_turn_id == inbox.messages[sr.message_id].turn_id

    # 5. Goal finishes -> ordinary messages drain in strict FIFO order (M1 before M2).
    assert resumed.current_turn_id is not None
    await inbox.completed("t", resumed.current_turn_id, "completed")
    assert inbox.messages[sr.message_id].state == "completed"
    resumed.strict_review = False
    store.put(resumed)
    completed_goal = await controller.on_turn_completed(
        "t",
        resumed.current_turn_id,
        "completed",
        'All done.\n<goal-status state="complete">Done</goal-status>',
    )
    assert completed_goal is not None
    assert completed_goal.status == GoalRunStatus.COMPLETE

    await inbox.pump("t")
    assert sent_messages == ["First ordinary"]
    await inbox.completed("t", inbox.messages[m1.message_id].turn_id, "completed")
    await inbox.pump("t")
    assert sent_messages == ["First ordinary", "Second ordinary"]
    await inbox.completed("t", inbox.messages[m2.message_id].turn_id, "completed")

    # 6. Verify strict-review hard gate is STILL enforced behind a Goal-held ordinary head.
    strict_goal = await controller.create_and_start(
        "t",
        GoalRunCreate(
            objective="Strict review gate check",
            strict_review=True,
            client_request_id="req-hol-strict",
        ),
    )
    strict_goal.status = GoalRunStatus.BLOCKED
    strict_goal.blocked_reason = GoalBlockedReason.STRICT_REVIEW
    strict_goal.dispatch_state = GoalDispatchState.IDLE
    strict_goal.current_turn_id = None
    store.put(strict_goal)

    m3 = await inbox.enqueue(
        "t", "user-1", "User", ChatMessageCreate(message="Third ordinary", call_id="m-3")
    )
    sr2 = await inbox.enqueue_subagent_result(
        "t",
        subagent_id="sa-strict",
        subagent_name="strict-helper",
        turn_id="t-strict",
        source_tab_id=None,
        call_id="call-strict",
        message="Late helper result.",
        label="Sub-agent result: strict-helper",
        status="completed",
    )
    await inbox.pump("t")
    assert inbox.messages[m3.message_id].waiting_reason == GOAL_OWNERSHIP_WAITING_REASON
    assert inbox.messages[sr2.message_id].state == "waiting"
    assert inbox.messages[sr2.message_id].waiting_reason == "Waiting for the Goal's review decision"


async def test_scheduled_turn_fires_while_goal_waits_on_subagents_and_result_still_resumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Goal parked on sub-agents releases the Chat for due timers, and the child still resumes it.

    This is the reported failure: the host Chat sits in ``waiting on sub-agent``
    with an idle dispatch lane, so the scheduled occurrence must run instead of
    being parked behind that state — and the child's finished result must still
    resume the Goal afterwards, in order.
    """
    from claude_hub.models import ScheduledTaskRunStatus, SessionKind
    from claude_hub.models.chat_message import ChatMessageEnvelope
    from claude_hub.services import ttyd_manager, workspace_manager

    store = GoalRunStore(tmp_path / "goals.json")
    sent: list[tuple[str, str]] = []
    running: dict[str, bool] = {"turn": False}

    async def fake_dispatch(goal: Any, prompt: str) -> str:
        return goal.pending_step_id or f"goal-turn-{len(sent)}"

    controller = GoalRunController(store=store, dispatch=fake_dispatch)
    monkeypatch.setattr(goal_run, "get_goal_manager", lambda: controller)

    async def fake_send_message(
        session: Any,
        text: str,
        attachments: Any,
        turn_id: str,
        *,
        before_delivery: Any = None,
        delivery: str = "turn",
        **kwargs: Any,
    ) -> None:
        if delivery == "inject" and running["turn"]:
            # A live turn that is not a Goal turn cannot absorb the result; the
            # transport parks it instead of interrupting that turn.
            raise NativeSteerUnavailable(
                "the active turn is not a Goal continuation", authoritative_unaccepted=True
            )
        if before_delivery:
            before_delivery()
        sent.append((delivery, text))

    manager = SimpleNamespace(
        turn_in_flight=AsyncMock(side_effect=lambda session: running["turn"]),
        idle_root_waiting_on_subagents=AsyncMock(return_value=False),
        can_steer_active_turn_in_place=Mock(return_value=False),
        send_message=AsyncMock(side_effect=fake_send_message),
        get_tailer=Mock(return_value=_tailer(protocol_turn=False, active_turn_id=None)),
    )
    monkeypatch.setattr(stream, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(stream, "_terminal_tab_session_or_404", lambda tab_id: SESSION)
    monkeypatch.setattr(stream, "_terminal_tab_stream_session", lambda tab_id: SESSION)
    monkeypatch.setattr(messages, "ensure_chat_runtime", AsyncMock(return_value=True))
    monkeypatch.setattr(messages, "_target", lambda tab_id: InboxTarget("inc"))

    inbox = ChatMessageInbox(
        tmp_path / "inbox.json",
        lambda tab_id: InboxTarget("inc"),
        messages._submit,
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    inbox.subagent_coalesce_seconds = 0.0
    monkeypatch.setattr(messages, "_inbox", inbox)

    goal = await controller.create_and_start(
        "t",
        GoalRunCreate(objective="Wait on worker then finish", client_request_id="req-sched-sub"),
    )
    assert goal.current_turn_id is not None
    blocked = await controller.on_turn_completed(
        "t",
        goal.current_turn_id,
        "completed",
        'Waiting on helper.\n<goal-status state="waiting_subagents">Waiting</goal-status>',
    )
    assert blocked is not None
    assert blocked.blocked_reason == GoalBlockedReason.WAITING_SUBAGENTS
    assert blocked.status == GoalRunStatus.BLOCKED
    assert blocked.dispatch_state == GoalDispatchState.IDLE

    # The real scheduler preparation runs before every scheduled submit.
    now = datetime.now(timezone.utc)
    run = SimpleNamespace(
        id="sched-sub",
        scheduled_task_id="task-sub",
        tab_id="t",
        client_turn_id="scheduled-sched-sub",
        status=ScheduledTaskRunStatus.QUEUED,
        waiting_reason=None,
        error=None,
        dispatch_attempts=0,
        dispatched_at=None,
        completed_at=None,
        scheduled_for=now,
        queued_at=now,
    )
    task = SimpleNamespace(
        id="task-sub",
        tab_id="t",
        enabled=True,
        run_at=None,
        last_run_at=None,
        next_run_at=now,
        agent_type=AgentType.CLAUDE,
    )
    tab = SimpleNamespace(
        id="t",
        session_kind=SessionKind.CHAT,
        workspace_role=None,
        agent_type=AgentType.CLAUDE,
        archived=False,
    )
    monkeypatch.setattr(workspace_manager, "scheduled_task_runs", {run.id: run})
    monkeypatch.setattr(workspace_manager, "scheduled_tasks", {task.id: task})
    monkeypatch.setattr(ttyd_manager, "get_tab", lambda tid: tab if tid == "t" else None)
    inbox.scheduled_prepare = workspace_manager._prepare_scheduled_intent

    scheduled = inbox.admit_scheduled(
        ChatMessageEnvelope(
            message_id="sched-sub",
            call_id="sched-sub",
            tab_id="t",
            turn_id="scheduled-sched-sub",
            state="queued",
            created_at=now,
            updated_at=now,
            status_url="",
            principal="scheduler",
            actor="scheduler",
            incarnation=inbox._target("t").incarnation,
            fingerprint="sched-sub",
            message="[Scheduled Task] patrol",
            sequence=0,
            scheduled_run_id="sched-sub",
            scheduled_task_id="task-sub",
            turn_metadata={"origin": "scheduled_task"},
        )
    )
    await inbox.pump("t")
    assert sent == [("turn", "[Scheduled Task] patrol")]
    assert inbox.messages[scheduled.message_id].state == "accepted"
    assert run.waiting_reason is None
    assert store.get(goal.id).status == GoalRunStatus.BLOCKED
    running["turn"] = True

    # The child finishes while the timer turn is still running: the result waits
    # behind it instead of being lost, and resumes the Goal once the turn ends.
    result = await inbox.enqueue_subagent_result(
        "t",
        subagent_id="sa-sub",
        subagent_name="helper",
        turn_id="t-sub-result",
        source_tab_id=None,
        call_id="call-sub-result",
        message="Helper finished cleanly.",
        label="Sub-agent result: helper",
        status="completed",
    )
    await inbox.pump("t")
    assert inbox.messages[result.message_id].state == "waiting"
    assert store.get(goal.id).status == GoalRunStatus.BLOCKED

    running["turn"] = False
    await inbox.completed("t", scheduled.turn_id, "completed")
    await inbox.pump("t")
    assert inbox.messages[result.message_id].state == "accepted"
    # The result resumes the parked Goal instead of opening a competing turn.
    assert [delivery for delivery, _ in sent] == ["turn"]
    resumed = store.get(goal.id)
    assert resumed.status == GoalRunStatus.ACTIVE
    assert resumed.current_turn_id == inbox.messages[result.message_id].turn_id


async def test_scheduled_submit_takes_the_idle_root_boundary_only(monkeypatch, tmp_path) -> None:
    """A provider turn that only waits on native children releases the Chat for a due timer.

    MASO keeps ``turn_in_flight`` until its whole agent tree settles, so a Chat
    that already delivered its root reply and is only "waiting on sub-agent(s)"
    still fails the generic busy check. A due scheduled turn must take that
    next-turn boundary instead, while every other message keeps the 409 park.
    """
    from claude_hub.models.chat_message import ChatMessageCreate, ChatMessageEnvelope

    store = GoalRunStore(tmp_path / "goals.json")
    sent: list[tuple[str, str]] = []

    async def fake_dispatch(goal: Any, prompt: str) -> str:
        return goal.pending_step_id or f"goal-turn-{len(sent)}"

    controller = GoalRunController(store=store, dispatch=fake_dispatch)
    monkeypatch.setattr(goal_run, "get_goal_manager", lambda: controller)

    async def fake_send_message(
        session: Any,
        text: str,
        attachments: Any,
        turn_id: str,
        *,
        before_delivery: Any = None,
        delivery: str = "turn",
        **kwargs: Any,
    ) -> None:
        if before_delivery:
            before_delivery()
        sent.append((delivery, text))

    manager = SimpleNamespace(
        turn_in_flight=AsyncMock(return_value=True),
        idle_root_waiting_on_subagents=AsyncMock(return_value=True),
        can_steer_active_turn_in_place=Mock(return_value=False),
        send_message=AsyncMock(side_effect=fake_send_message),
        get_tailer=Mock(return_value=_tailer(protocol_turn=False, active_turn_id="turn-1")),
    )
    monkeypatch.setattr(stream, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(stream, "_terminal_tab_session_or_404", lambda tab_id: SESSION)
    monkeypatch.setattr(stream, "_terminal_tab_stream_session", lambda tab_id: SESSION)
    monkeypatch.setattr(messages, "ensure_chat_runtime", AsyncMock(return_value=True))
    monkeypatch.setattr(messages, "_target", lambda tab_id: InboxTarget("inc"))

    inbox = ChatMessageInbox(
        tmp_path / "inbox.json",
        lambda tab_id: InboxTarget("inc"),
        messages._submit,
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    monkeypatch.setattr(messages, "_inbox", inbox)

    now = datetime.now(timezone.utc)
    scheduled = inbox.admit_scheduled(
        ChatMessageEnvelope(
            message_id="idle-root",
            call_id="idle-root",
            tab_id="t",
            turn_id="scheduled-idle-root",
            state="queued",
            created_at=now,
            updated_at=now,
            status_url="",
            principal="scheduler",
            actor="scheduler",
            incarnation=inbox._target("t").incarnation,
            fingerprint="idle-root",
            message="[Scheduled Task] patrol",
            sequence=0,
            scheduled_run_id="idle-root",
            scheduled_task_id="task-idle-root",
            turn_metadata={"origin": "scheduled_task"},
        )
    )
    await inbox.pump("t")
    assert sent == [("next_turn", "[Scheduled Task] patrol")]
    assert inbox.messages[scheduled.message_id].state == "accepted"
    manager.idle_root_waiting_on_subagents.assert_awaited()

    # Everything that is not a due timer keeps the plain busy park.
    await inbox.completed("t", scheduled.turn_id, "completed")
    ordinary = await inbox.enqueue(
        "t", "user-1", "User", ChatMessageCreate(message="Also do this", call_id="ordinary-1")
    )
    await inbox.pump("t")
    assert sent == [("next_turn", "[Scheduled Task] patrol")]
    assert inbox.messages[ordinary.message_id].state == "waiting"
    assert inbox.messages[ordinary.message_id].waiting_reason == "Waiting for the current Chat turn"


async def test_parked_scheduled_head_yields_to_a_result_that_joins_the_live_goal_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A scheduled turn parked by Goal ownership must not fence off a child result.

    A scheduled occurrence is admitted while the Goal still owns the Chat, so it
    parks at the FIFO head. The finished child result behind it is exactly what
    the live Goal turn can absorb in place; pre-fix the parked head was retried
    on every pass and the result behind it was never even probed. Once the Goal
    releases the lane, the parked occurrence runs in order and the result is not
    replayed.
    """
    from claude_hub.models.chat_message import ChatMessageEnvelope

    store = GoalRunStore(tmp_path / "goals.json")
    sent: list[tuple[str, str]] = []
    active_turn: dict[str, str | None] = {"id": None}

    async def fake_dispatch(goal: Any, prompt: str) -> str:
        turn = goal.pending_step_id or f"goal-turn-{len(sent)}"
        active_turn["id"] = turn
        return turn

    controller = GoalRunController(store=store, dispatch=fake_dispatch)
    monkeypatch.setattr(goal_run, "get_goal_manager", lambda: controller)

    async def fake_send_message(
        session: Any,
        text: str,
        attachments: Any,
        turn_id: str,
        *,
        before_delivery: Any = None,
        delivery: str = "turn",
        **kwargs: Any,
    ) -> None:
        if before_delivery:
            before_delivery()
        sent.append((delivery, text))

    manager = SimpleNamespace(
        turn_in_flight=AsyncMock(side_effect=lambda session: active_turn["id"]),
        idle_root_waiting_on_subagents=AsyncMock(return_value=False),
        # The live Goal turn can absorb a finished child result in place.
        can_steer_active_turn_in_place=Mock(side_effect=lambda session: bool(active_turn["id"])),
        send_message=AsyncMock(side_effect=fake_send_message),
        get_tailer=Mock(
            side_effect=lambda session: SimpleNamespace(
                _goal_protocol_turn=True,
                _active_turn_id=active_turn["id"],
                _active_turn_metadata={"origin": "goal"},
                can_inject_active_turn_in_place=lambda: True,
                has_pending_question=lambda: False,
            )
        ),
    )
    monkeypatch.setattr(stream, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(stream, "_terminal_tab_session_or_404", lambda tab_id: SESSION)
    monkeypatch.setattr(stream, "_terminal_tab_stream_session", lambda tab_id: SESSION)
    monkeypatch.setattr(messages, "ensure_chat_runtime", AsyncMock(return_value=True))
    monkeypatch.setattr(messages, "_target", lambda tab_id: InboxTarget("inc"))

    inbox = ChatMessageInbox(
        tmp_path / "inbox.json",
        lambda tab_id: InboxTarget("inc"),
        messages._submit,
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    inbox.subagent_coalesce_seconds = 0.0
    monkeypatch.setattr(messages, "_inbox", inbox)

    goal = await controller.create_and_start(
        "t",
        GoalRunCreate(objective="Wait on worker then finish", client_request_id="req-sched-hol"),
    )
    assert goal.current_turn_id is not None
    active_turn["id"] = goal.current_turn_id

    # The real scheduler preparation runs before every scheduled submit and parks
    # the occurrence while the Goal owns the Chat lane.
    from claude_hub.models import ScheduledTaskRunStatus, SessionKind
    from claude_hub.services import ttyd_manager, workspace_manager

    now = datetime.now(timezone.utc)
    run = SimpleNamespace(
        id="sched-hol",
        scheduled_task_id="task-hol",
        tab_id="t",
        client_turn_id="scheduled-sched-hol",
        status=ScheduledTaskRunStatus.QUEUED,
        waiting_reason=None,
        error=None,
        dispatch_attempts=0,
        dispatched_at=None,
        completed_at=None,
        scheduled_for=now,
        queued_at=now,
    )
    task = SimpleNamespace(
        id="task-hol",
        tab_id="t",
        enabled=True,
        run_at=None,
        last_run_at=None,
        next_run_at=now,
        agent_type=AgentType.CLAUDE,
    )
    tab = SimpleNamespace(
        id="t",
        session_kind=SessionKind.CHAT,
        workspace_role=None,
        agent_type=AgentType.CLAUDE,
        archived=False,
    )
    monkeypatch.setattr(workspace_manager, "scheduled_task_runs", {run.id: run})
    monkeypatch.setattr(workspace_manager, "scheduled_tasks", {task.id: task})
    monkeypatch.setattr(ttyd_manager, "get_tab", lambda tid: tab if tid == "t" else None)
    inbox.scheduled_prepare = workspace_manager._prepare_scheduled_intent

    # 1. A due occurrence is admitted while the Goal owns the Chat and parks.
    scheduled = inbox.admit_scheduled(
        ChatMessageEnvelope(
            message_id="sched-hol",
            call_id="sched-hol",
            tab_id="t",
            turn_id="scheduled-sched-hol",
            state="queued",
            created_at=now,
            updated_at=now,
            status_url="",
            principal="scheduler",
            actor="scheduler",
            incarnation=inbox._target("t").incarnation,
            fingerprint="sched-hol",
            message="[Scheduled Task] patrol",
            sequence=0,
            scheduled_run_id="sched-hol",
            scheduled_task_id="task-hol",
            turn_metadata={"origin": "scheduled_task"},
        )
    )
    await inbox.pump("t")
    assert inbox.messages[scheduled.message_id].state == "waiting"
    assert inbox.messages[scheduled.message_id].waiting_reason == "waiting for the active Goal"
    assert sent == []

    # 2. The finished child result behind the parked head joins the live Goal turn.
    result = await inbox.enqueue_subagent_result(
        "t",
        subagent_id="sa-sched-hol",
        subagent_name="helper",
        turn_id="t-sched-hol",
        source_tab_id=None,
        call_id="call-sched-hol",
        message="Helper finished cleanly.",
        label="Sub-agent result: helper",
        status="completed",
    )
    await inbox.pump("t")
    assert inbox.messages[result.message_id].state == "accepted"
    assert [delivery for delivery, _ in sent] == ["inject"]
    assert inbox.messages[scheduled.message_id].state == "waiting"
    still_running = store.get(goal.id)
    assert still_running.status == GoalRunStatus.ACTIVE
    assert still_running.current_turn_id == goal.current_turn_id

    # 3. The Goal parks on sub-agents; the queued occurrence then runs in order.
    blocked = await controller.on_turn_completed(
        "t",
        goal.current_turn_id,
        "completed",
        'Waiting on helper.\n<goal-status state="waiting_subagents">Waiting</goal-status>',
    )
    assert blocked is not None
    assert blocked.blocked_reason == GoalBlockedReason.WAITING_SUBAGENTS
    active_turn["id"] = None
    await inbox.completed("t", inbox.messages[result.message_id].turn_id, "completed")
    await inbox.pump("t")
    assert [delivery for delivery, _ in sent] == ["inject", "turn"]
    assert "patrol" in sent[-1][1]
    assert inbox.messages[scheduled.message_id].state == "accepted"


async def test_pump_coalescing_commits_atomically_and_recovers_on_save_fault(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Coalescing writes merged + cancelled envelopes in one atomic transaction before callbacks."""
    from claude_hub.models.chat_message import ChatMessageEnvelope
    from claude_hub.models.schemas import AgentType
    from claude_hub.models.subagent import Subagent, SubagentTurn, SubagentTurnStatus
    from claude_hub.services import chat_message_inbox_persistence as persistence
    from claude_hub.services import subagent_parent_notify, subagents

    ts = datetime(2026, 12, 12, tzinfo=timezone.utc)
    inbox_path = tmp_path / "inbox.json"
    terminal_events: list[str] = []
    delivered_items: list[ChatMessageEnvelope] = []

    async def submit(item: ChatMessageEnvelope, before_delivery: Any) -> None:
        before_delivery()
        delivered_items.append(item.model_copy(deep=True))

    inbox = ChatMessageInbox(
        inbox_path,
        lambda tab_id: InboxTarget("inc"),
        submit,
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    inbox.on_terminal = lambda item: terminal_events.append(item.message_id)

    def _mk_env(idx: int) -> ChatMessageEnvelope:
        mid = f"env-atom-{idx}"
        entry: dict[str, Any] = {
            "subagent_id": f"sa-atom-{idx}",
            "subagent_name": f"worker-{idx}",
            "subagent_turn_id": f"t-atom-{idx}",
            "source_tab_id": None,
            "call_id": f"call-atom-{idx}",
            "fingerprint": f"fp-atom-{idx}",
            "label": f"Sub-agent result: worker-{idx}",
            "message": f"Worker {idx} output.",
            "status": "completed",
        }
        return ChatMessageEnvelope(
            kind="subagent_result",
            label=entry["label"],
            turn_metadata={
                "origin": "hub_message",
                "hub_message": {
                    "message_id": mid,
                    "actor": f"Sub-agent: worker-{idx}",
                    "subagent_id": entry["subagent_id"],
                    "subagent_turn_id": entry["subagent_turn_id"],
                    "subagent_results": [entry],
                },
            },
            message_id=mid,
            call_id=entry["call_id"],
            tab_id="tab-atom",
            turn_id=f"hub-message-{mid}",
            state="queued",
            created_at=ts,
            updated_at=ts,
            status_url=f"/api/workspaces/tabs/tab-atom/messages/{mid}",
            principal="subagent",
            actor=f"Sub-agent: worker-{idx}",
            incarnation=inbox._target("tab-atom").incarnation,
            fingerprint=entry["fingerprint"],
            message=entry["message"],
            sequence=idx,
        )

    e1, e2 = _mk_env(1), _mk_env(2)
    inbox.messages[e1.message_id] = e1
    inbox.messages[e2.message_id] = e2
    inbox._save(dirty=(e1.message_id, e2.message_id))

    def _mk_sub(idx: int, mid: str) -> Subagent:
        return Subagent(
            id=f"sa-atom-{idx}",
            name=f"worker-{idx}",
            agent_type=AgentType.CODEX,
            cwd="/tmp",
            created_at=ts,
            parent_tab_id="tab-atom",
            turns=[
                SubagentTurn(
                    turn_id=f"t-atom-{idx}",
                    status=SubagentTurnStatus.COMPLETED,
                    started_at=ts,
                    timeout_seconds=60,
                    parent_notify_status="queued",
                    parent_notify_message_id=mid,
                )
            ],
        )

    fake_service = SimpleNamespace(
        _shutting_down=False,
        _subagents={
            "sa-atom-1": _mk_sub(1, e1.message_id),
            "sa-atom-2": _mk_sub(2, e2.message_id),
        },
    )
    monkeypatch.setattr(subagents, "_service", fake_service)

    # Inject a storage failure on the coalescing transaction.
    real_write_slice = persistence.write_document_slice
    recorded_dirty_batches: list[set[str]] = []
    fail_once = {"armed": True}

    def fault_write_slice(path: Path, *args: Any, **kwargs: Any) -> None:
        msg_items = (kwargs.get("items") or {}).get("messages") or {}
        if msg_items:
            recorded_dirty_batches.append(
                {str(row.get("message_id")) for row in msg_items.values() if isinstance(row, dict)}
            )
        if fail_once["armed"] and msg_items:
            fail_once["armed"] = False
            raise OSError("simulated disk write failure mid-coalesce")
        real_write_slice(path, *args, **kwargs)

    monkeypatch.setattr(persistence, "write_document_slice", fault_write_slice)

    with pytest.raises(OSError, match="simulated disk write failure"):
        await inbox.pump("tab-atom")

    # Fault aborted before callbacks/repointing and rolled back memory + disk cleanly.
    assert terminal_events == []
    assert fake_service._subagents["sa-atom-2"].turns[0].parent_notify_message_id == e2.message_id
    assert inbox.messages[e1.message_id].state == "queued"
    assert inbox.messages[e2.message_id].state == "queued"
    assert (
        len(subagent_parent_notify.extract_subagent_envelope_entries(inbox.messages[e1.message_id]))
        == 1
    )

    # Restarting from disk recovers BOTH pending sub-agent results intact.
    restarted = ChatMessageInbox(
        inbox_path,
        lambda tab_id: InboxTarget("inc"),
        submit,
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    restarted.on_terminal = lambda item: terminal_events.append(item.message_id)
    assert restarted.messages[e1.message_id].state == "queued"
    assert restarted.messages[e2.message_id].state == "queued"

    # Now retry pump with healthy storage: both envelopes commit in ONE atomic slice write.
    recorded_dirty_batches.clear()
    await restarted.pump("tab-atom")

    coalesce_writes = [
        keys for keys in recorded_dirty_batches if {e1.message_id, e2.message_id}.issubset(keys)
    ]
    assert len(coalesce_writes) == 1
    assert terminal_events == [e2.message_id]
    assert fake_service._subagents["sa-atom-2"].turns[0].parent_notify_message_id == e1.message_id
    assert len(delivered_items) == 1
    assert "sa-atom-1" in delivered_items[0].message
    assert "sa-atom-2" in delivered_items[0].message


async def test_legacy_oversized_subagent_envelope_splits_before_standalone_delivery_without_loss(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Upgrading/draining a legacy 100-entry oversized envelope splits atomically with zero drops."""
    from claude_hub.models.chat_message import ChatMessageEnvelope
    from claude_hub.models.schemas import AgentType
    from claude_hub.models.subagent import Subagent, SubagentTurn, SubagentTurnStatus
    from claude_hub.services import subagent_parent_notify, subagents

    ts = datetime(2026, 12, 12, tzinfo=timezone.utc)
    inbox_path = tmp_path / "inbox.json"
    legacy_id = "legacy-oversized-100"

    # Build a legacy single envelope carrying 100 sub-agent entries (> 16 KB combined).
    legacy_entries = [
        {
            "subagent_id": f"sa-leg-{i:03d}",
            "subagent_name": f"worker-{i:03d}",
            "subagent_turn_id": f"t-leg-{i:03d}",
            "source_tab_id": None,
            "call_id": f"call-leg-{i:03d}",
            "fingerprint": f"fp-leg-{i:03d}",
            "label": f"Sub-agent result: worker-{i:03d}",
            "status": "completed",
            "provider": "codex",
            "model": "gpt-5.4",
            "message": (
                f"第 {i:03d} 路子代理完成全部模块回归校验与日志比对，"
                f"核心结论与 diff 证据已写入 report_{i:03d}.md，"
                f"关键变更位于 backend/claude_hub/services/module_{i:03d}.py，无未决阻塞风险。"
            ),
        }
        for i in range(1, 101)
    ]
    legacy_env = ChatMessageEnvelope(
        kind="subagent_result",
        label="Sub-agent results (100)",
        turn_metadata={
            "origin": "hub_message",
            "hub_message": {
                "message_id": legacy_id,
                "actor": "Sub-agents (100)",
                "subagent_id": "sa-leg-100",
                "subagent_turn_id": "t-leg-100",
                "subagent_results": legacy_entries,
            },
        },
        message_id=legacy_id,
        call_id="call-leg-100",
        tab_id="t",
        turn_id=f"hub-message-{legacy_id}",
        state="queued",
        created_at=ts,
        updated_at=ts,
        status_url=f"/api/workspaces/tabs/t/messages/{legacy_id}",
        principal="subagent",
        actor="Sub-agents (100)",
        incarnation="inc",
        fingerprint="fp-leg-100",
        message="legacy oversized batch",
        sequence=1,
    )

    # Persist the legacy envelope to disk, then reload in a fresh inbox (upgrade/restart path).
    seeder = ChatMessageInbox(
        inbox_path,
        lambda tab_id: InboxTarget("inc"),
        AsyncMock(),
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    legacy_env.incarnation = seeder._target("t").incarnation
    seeder.messages[legacy_id] = legacy_env
    seeder._save(dirty=(legacy_id,))

    fake_subs = {
        f"sa-leg-{i:03d}": Subagent(
            id=f"sa-leg-{i:03d}",
            name=f"worker-{i:03d}",
            agent_type=AgentType.CODEX,
            cwd="/tmp",
            created_at=ts,
            parent_tab_id="t",
            turns=[
                SubagentTurn(
                    turn_id=f"t-leg-{i:03d}",
                    status=SubagentTurnStatus.COMPLETED,
                    started_at=ts,
                    timeout_seconds=60,
                    parent_notify_status="queued",
                    parent_notify_message_id=legacy_id,
                )
            ],
        )
        for i in range(1, 101)
    }

    def observe_terminal(message_id: str, state: str, error: str | None = None) -> None:
        if state != "completed":
            return
        for rec in fake_subs.values():
            for turn in rec.turns:
                if turn.parent_notify_message_id == message_id:
                    turn.parent_notify_status = "delivered"

    fake_service = SimpleNamespace(
        _shutting_down=False,
        _subagents=fake_subs,
        observe_parent_notification_terminal=observe_terminal,
    )
    monkeypatch.setattr(subagents, "_service", fake_service)

    delivered_turns: list[tuple[str, str, dict[str, Any]]] = []

    async def fake_send(
        session: Any,
        text: str,
        attachments: Any,
        turn_id: str,
        *,
        turn_metadata: dict[str, Any] | None = None,
        before_delivery: Any = None,
        **kwargs: Any,
    ) -> None:
        if before_delivery:
            before_delivery()
        delivered_turns.append((turn_id, text, dict(turn_metadata or {})))

    manager = SimpleNamespace(
        turn_in_flight=AsyncMock(return_value=False),
        can_steer_active_turn_in_place=Mock(return_value=False),
        send_message=AsyncMock(side_effect=fake_send),
        get_tailer=Mock(return_value=_tailer(protocol_turn=False, active_turn_id=None)),
    )
    monkeypatch.setattr(stream, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(stream, "_terminal_tab_session_or_404", lambda tab_id: SESSION)
    monkeypatch.setattr(stream, "_terminal_tab_stream_session", lambda tab_id: SESSION)
    monkeypatch.setattr(messages, "ensure_chat_runtime", AsyncMock(return_value=True))
    monkeypatch.setattr(messages, "_target", lambda tab_id: InboxTarget("inc"))
    monkeypatch.setattr(
        goal_run,
        "get_goal_manager",
        lambda: SimpleNamespace(
            active_goal_for_tab=lambda tab_id: None,
            refresh_current=AsyncMock(return_value=None),
        ),
    )

    inbox = ChatMessageInbox(
        inbox_path,
        lambda tab_id: InboxTarget("inc"),
        messages._submit,
        AsyncMock(return_value=InboxEvidence("absent")),
    )
    inbox.on_terminal = messages._observe_terminal
    monkeypatch.setattr(messages, "_inbox", inbox)

    # First pump splits the legacy 100-entry envelope BEFORE dispatch into batch 1 + queued overflow.
    await inbox.pump("t")
    assert len(delivered_turns) == 1
    first_turn_id, first_text, first_meta = delivered_turns[0]
    assert len(first_text.encode("utf-8")) <= 16_000
    queued_overflows = [
        m for m in inbox.messages.values() if m.message_id != legacy_id and m.state == "queued"
    ]
    assert len(queued_overflows) == 1
    overflow = queued_overflows[0]

    # Complete batch 1: ONLY batch 1 turns become delivered; deferred turns remain queued on overflow.
    await inbox.completed("t", first_turn_id, "completed")
    delivered_after_first = {
        sid for sid, rec in fake_subs.items() if rec.turns[0].parent_notify_status == "delivered"
    }
    queued_after_first = {
        sid
        for sid, rec in fake_subs.items()
        if rec.turns[0].parent_notify_status == "queued"
        and rec.turns[0].parent_notify_message_id == overflow.message_id
    }
    assert 0 < len(delivered_after_first) < 100
    assert len(delivered_after_first) + len(queued_after_first) == 100
    assert delivered_after_first.isdisjoint(queued_after_first)
    first_meta_ids = {
        e["subagent_id"] for e in (first_meta.get("hub_message") or {}).get("subagent_results", [])
    }
    assert first_meta_ids == delivered_after_first

    # Continue draining until every overflow batch has been delivered.
    for _ in range(10):
        before = len(delivered_turns)
        await inbox.pump("t")
        if len(delivered_turns) == before:
            break
        await inbox.completed("t", delivered_turns[-1][0], "completed")

    # Every single one of the 100 legacy entries was delivered across bounded turns with zero loss.
    assert len(delivered_turns) >= 2
    delivered_ids_in_prompts: list[str] = []
    for _, text, meta in delivered_turns:
        assert len(text.encode("utf-8")) <= 16_000
        for entry in (meta.get("hub_message") or {}).get("subagent_results", []):
            sid = str(entry["subagent_id"])
            assert sid in text
            delivered_ids_in_prompts.append(sid)

    expected_ids = {f"sa-leg-{i:03d}" for i in range(1, 101)}
    assert len(delivered_ids_in_prompts) == 100
    assert set(delivered_ids_in_prompts) == expected_ids
    assert all(rec.turns[0].parent_notify_status == "delivered" for rec in fake_subs.values())
    assert not any(m.blocks_queue for m in inbox.messages.values())

    # Direct messages._submit safeguard: if live sibling status shrinks effective budget below
    # the envelope's entries, _submit splits unincluded entries atomically before send_message.
    monkeypatch.setattr(subagent_parent_notify, "_WAKEUP_HARD_MAX_BYTES", 1_100)
    monkeypatch.setattr(
        subagent_parent_notify,
        "format_sibling_subagent_status",
        lambda tab_id, exclude_subagent_ids=None: "[Parent Sub-agents Status]\n"
        + ("running " * 40),
    )
    direct_entries = [
        {
            "subagent_id": f"sa-dir-{i}",
            "subagent_name": f"dir-{i}",
            "subagent_turn_id": f"t-dir-{i}",
            "call_id": f"call-dir-{i}",
            "fingerprint": f"fp-dir-{i}",
            "message": f"Direct item {i} " + ("细节说明" * 40),
        }
        for i in range(1, 7)
    ]
    direct_env = ChatMessageEnvelope(
        kind="subagent_result",
        label="Sub-agent results (6)",
        turn_metadata={
            "origin": "hub_message",
            "hub_message": {
                "message_id": "direct-oversized",
                "actor": "Sub-agents (6)",
                "subagent_id": "sa-dir-6",
                "subagent_turn_id": "t-dir-6",
                "subagent_results": direct_entries,
            },
        },
        message_id="direct-oversized",
        call_id="call-dir-6",
        tab_id="t",
        turn_id="hub-message-direct-oversized",
        state="dispatching",
        created_at=ts,
        updated_at=ts,
        status_url="/api/workspaces/tabs/t/messages/direct-oversized",
        principal="subagent",
        actor="Sub-agents (6)",
        incarnation=inbox._target("t").incarnation,
        fingerprint="fp-dir-6",
        message="direct batch",
        sequence=500,
    )
    inbox.messages[direct_env.message_id] = direct_env
    inbox._save(dirty=(direct_env.message_id,))
    delivered_turns.clear()
    await messages._submit(direct_env, lambda: inbox._before_delivery(direct_env.message_id))
    assert len(delivered_turns) == 1
    _, dir_text, dir_meta = delivered_turns[0]
    assert len(dir_text.encode("utf-8")) <= 1_100
    sent_dir_ids = {
        e["subagent_id"] for e in (dir_meta.get("hub_message") or {}).get("subagent_results", [])
    }
    overflow_dir = [
        m
        for m in inbox.messages.values()
        if m.state == "queued" and m.message_id != direct_env.message_id
    ]
    assert len(overflow_dir) == 1
    deferred_dir_ids = {
        e["subagent_id"]
        for e in subagent_parent_notify.extract_subagent_envelope_entries(overflow_dir[0])
    }
    assert 0 < len(sent_dir_ids) < 6
    assert sent_dir_ids | deferred_dir_ids == {f"sa-dir-{i}" for i in range(1, 7)}
    assert sent_dir_ids.isdisjoint(deferred_dir_ids)
