import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from claude_hub.api import agent_stream as stream_api
from claude_hub.api import goal_runs as goal_api
from claude_hub.auth.dependencies import get_current_user
from claude_hub.main import app
from claude_hub.models import (
    GoalDispatchState,
    GoalRunCreate,
    GoalRunStatus,
    SessionKind,
    User,
)
from claude_hub.services.goal_run import GoalRunController, GoalRunStore
from claude_hub.services.local_storage import read_document


@pytest.fixture()
def goal_client(monkeypatch, tmp_path):
    async def dispatch(goal, prompt):
        return "initial-turn"

    manager = GoalRunController(GoalRunStore(tmp_path / "goals.json"), dispatch)
    stream_session = SimpleNamespace(id="terminal-tab-tab-1", chat_mode="default")
    stream_manager = SimpleNamespace(turn_in_flight=lambda session: _return_false())
    monkeypatch.setattr(goal_api, "get_goal_manager", lambda: manager)
    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda tab_id: stream_session)
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: stream_manager)
    monkeypatch.setattr(
        goal_api.ttyd_manager,
        "get_tab",
        lambda tab_id: SimpleNamespace(session_kind=SessionKind.CHAT, workspace_role=None),
    )
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="local", name="Local", email="local@example.test"
    )
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_goal_api_lifecycle_and_idempotency(goal_client: TestClient, monkeypatch) -> None:
    create = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Finish it", "client_request_id": "create-1"},
    )
    assert create.status_code == 201, create.text
    goal = create.json()
    assert goal["status"] == "active"
    assert "token_budget" not in goal
    assert "max_turns" not in goal
    assert goal["current_turn_id"] == "initial-turn"

    # A network retry must replay the successful create even though that
    # Goal's own first turn is now in flight.
    stream_manager = SimpleNamespace(turn_in_flight=lambda session: _return_true())
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: stream_manager)
    replay = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Finish it", "client_request_id": "create-1"},
    )
    assert replay.json()["id"] == goal["id"]
    conflicting_replay = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Different", "client_request_id": "create-1"},
    )
    assert conflicting_replay.status_code == 409
    assert goal_client.get("/api/tabs/tab-1/goal/current").json()["id"] == goal["id"]
    assert goal_client.get(f"/api/goals/{goal['id']}").status_code == 200

    paused = goal_client.post(
        f"/api/goals/{goal['id']}/pause", json={"client_request_id": "pause-1"}
    )
    assert paused.json()["status"] == GoalRunStatus.PAUSED.value
    changed = goal_client.patch(
        f"/api/goals/{goal['id']}/budget",
        json={"client_request_id": "budget-1", "token_budget": 500},
    )
    assert changed.status_code == 410
    assert "removed" in changed.json()["detail"]
    assert goal_client.get(f"/api/goals/{goal['id']}").json()["status"] == "paused"


def test_goal_api_rejects_non_direct_chat(goal_client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(
        goal_api.ttyd_manager,
        "get_tab",
        lambda tab_id: SimpleNamespace(session_kind=SessionKind.TERMINAL, workspace_role=None),
    )
    response = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Nope", "client_request_id": "create-1"},
    )
    assert response.status_code == 400


def test_legacy_protocol_failure_can_be_explicitly_completed_with_strict_history(
    goal_client,
):
    from claude_hub.services.goal_signals import MISSING_GOAL_SIGNAL_MESSAGE

    manager = goal_api.get_goal_manager()
    goal = manager.create(
        "tab-1",
        GoalRunCreate(objective="Verify", client_request_id="legacy", strict_review=True),
    )
    goal.status = GoalRunStatus.FAILED
    goal.status_message = MISSING_GOAL_SIGNAL_MESSAGE
    goal.turns_completed = 2
    goal.completed_turn_ids = ["interrupted", "delivered"]
    manager.store.put(goal)
    body = {"client_request_id": "human-override"}
    for _ in range(2):
        response = goal_client.post(f"/api/goals/{goal.id}/complete", json=body)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "complete"
        assert result["status_message"].startswith("Manually completed by user")
        assert result["strict_review_rounds"] == 0
        assert result["completed_turn_ids"] == goal.completed_turn_ids
    assert goal_client.get("/api/tabs/tab-1/goal/current").json()["status"] == "complete"


@pytest.mark.parametrize(
    "patch",
    [
        {"status_message": "turn ended with status failed"},
        {"status": GoalRunStatus.CANCELLED},
        {"dispatch_state": GoalDispatchState.UNCERTAIN},
        {"current_turn_id": "unknown"},
        {"pending_step_id": "pending"},
        {"strict_review_in_progress": True},
    ],
)
def test_manual_completion_does_not_reclassify_other_failures(goal_client, patch):
    from claude_hub.services.goal_signals import MISSING_GOAL_SIGNAL_MESSAGE

    manager = goal_api.get_goal_manager()
    goal = manager.create("tab-1", GoalRunCreate(objective="Verify", client_request_id="legacy"))
    goal.status = GoalRunStatus.FAILED
    goal.status_message = MISSING_GOAL_SIGNAL_MESSAGE
    goal = goal.model_copy(update=patch)
    manager.store.put(goal)
    response = goal_client.post(
        f"/api/goals/{goal.id}/complete", json={"client_request_id": "override"}
    )
    assert response.status_code == 409


def test_manual_completion_cannot_revive_an_old_failure_after_replacement(goal_client):
    from claude_hub.services.goal_signals import MISSING_GOAL_SIGNAL_MESSAGE

    manager = goal_api.get_goal_manager()
    old = manager.create("tab-1", GoalRunCreate(objective="Old", client_request_id="old"))
    old.status = GoalRunStatus.FAILED
    old.status_message = MISSING_GOAL_SIGNAL_MESSAGE
    manager.store.put(old)
    new = manager.create("tab-1", GoalRunCreate(objective="New", client_request_id="new"))
    response = goal_client.post(
        f"/api/goals/{old.id}/complete", json={"client_request_id": "override"}
    )
    assert response.status_code == 409
    assert manager.current("tab-1").id == new.id


def test_goal_api_rejects_create_while_chat_turn_is_running(
    goal_client: TestClient, monkeypatch
) -> None:
    stream_manager = SimpleNamespace(turn_in_flight=lambda session: _return_true())
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: stream_manager)

    response = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Wait first", "client_request_id": "create-busy"},
    )

    assert response.status_code == 409
    assert "current Chat turn" in response.json()["detail"]


@pytest.mark.asyncio
async def test_goal_runtime_callbacks_use_direct_chat_transport(monkeypatch, tmp_path) -> None:
    sent: list[tuple[object, stream_api.AgentStreamSendRequest, object, dict[str, object]]] = []
    cancelled: list[object] = []
    session = SimpleNamespace(id="terminal-tab-tab-1")
    manager = SimpleNamespace(
        cancel_turn=lambda value, expected_turn_id=None: _record_cancel(
            cancelled, (value, expected_turn_id)
        )
    )

    async def send(session_arg, payload, manager_arg, **kwargs):
        sent.append((session_arg, payload, manager_arg, kwargs))

    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda tab_id: session)
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(stream_api, "_send_to_native", send)
    controller = GoalRunController(GoalRunStore(tmp_path / "goals.json"))
    goal = controller.create(
        "tab-1", GoalRunCreate(objective="Finish it", client_request_id="create-1")
    )
    goal.pending_step_id = "step-1"
    goal.current_turn_id = "step-1"

    turn_id = await goal_api._dispatch_goal_turn(goal, "continue safely")
    assert turn_id == "step-1"
    assert sent[0][0] is session
    assert sent[0][1].client_turn_id == "step-1"
    assert sent[0][1].text == "continue safely"
    assert sent[0][2] is manager
    assert sent[0][1].delivery == "normal"
    assert sent[0][3] == {
        "visible_text": "Continue active Goal",
        "turn_metadata": {
            "origin": "goal",
            "protocol": "goal-continuation-v1",
        },
    }
    await goal_api._cancel_goal_turn(goal)
    assert cancelled == [(session, "step-1")]


@pytest.mark.asyncio
async def test_cancel_goal_turn_for_steer_skips_pre_cancel_when_active_steering_supported(
    monkeypatch, tmp_path
) -> None:
    cancelled: list[object] = []
    session = SimpleNamespace(id="terminal-tab-tab-1")
    transport = SimpleNamespace(
        turn_in_flight=True,
        supports_active_steering=True,
        steer_active_turn=lambda text, images: _return_true(),
        _delivery_uncertain=False,
        _needs_abort=False,
        _pending_confirmations={},
        _has_active_subagents=lambda: True,
    )
    tailer = SimpleNamespace(
        _active_turn_id="step-1",
        _active_turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
        native_transport=transport,
    )
    manager = SimpleNamespace(
        get_tailer=lambda sid: tailer if sid == session.id else None,
        active_turn_id=lambda sess: asyncio.sleep(0, result=tailer._active_turn_id),
        turn_in_flight=lambda sess: _return_true(),
        cancel_turn=lambda value, expected_turn_id=None: _record_cancel(
            cancelled, (value, expected_turn_id)
        ),
    )
    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda tab_id: session)
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: manager)
    controller = GoalRunController(GoalRunStore(tmp_path / "goals.json"))
    goal = controller.create(
        "tab-1", GoalRunCreate(objective="Finish it", client_request_id="create-1")
    )
    goal.pending_step_id = "step-1"
    goal.current_turn_id = "step-1"

    # Steer handoff keeps the active turn in flight for _dispatch_goal_turn(delivery="steer").
    await goal_api._cancel_goal_turn(goal, for_steer=True)
    assert cancelled == []

    # Explicit pause/clear (for_steer=False) still cancels the turn.
    await goal_api._cancel_goal_turn(goal, for_steer=False)
    assert cancelled == [(session, "step-1")]

    # When the unified ProviderSession.can_steer_in_place() probe returns False
    # (e.g., MASO root-only blocking confirmation, Codex pending question, or
    # non-reusable Claude process), _cancel_goal_turn(for_steer=True) falls back to pre-cancel.
    cancelled.clear()
    transport.can_steer_in_place = lambda: False
    await goal_api._cancel_goal_turn(goal, for_steer=True)
    assert cancelled == [(session, "step-1")]


@pytest.mark.asyncio
async def test_unknown_goal_turn_identity_never_cancels_an_unrelated_turn(monkeypatch, tmp_path):
    calls = []
    session = SimpleNamespace(id="terminal-tab-tab-1")
    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda tab_id: session)
    monkeypatch.setattr(
        stream_api,
        "_get_tab_tailer_manager",
        lambda: SimpleNamespace(
            turn_in_flight=lambda session: _return_true(),
            cancel_turn=lambda *args, **kwargs: _record_cancel(calls, args),
        ),
    )
    manager = GoalRunController(GoalRunStore(tmp_path / "goals.json"))
    goal = manager.create("tab-1", GoalRunCreate(objective="Finish it", client_request_id="create"))
    with pytest.raises(RuntimeError, match="identity"):
        await goal_api._cancel_goal_turn(goal)
    assert calls == []


async def _record_cancel(calls: list[object], session: object) -> bool:
    calls.append(session)
    return True


async def _return_false() -> bool:
    return False


async def _return_true() -> bool:
    return True


def _attach_exact_question_owner(monkeypatch, tmp_path, stream_manager, mode):
    from claude_hub.services.agent_stream.question_answers import answers
    from claude_hub.services.chat_message_inbox import (
        ChatMessageInbox,
        InboxEvidence,
        InboxTarget,
    )

    session = SimpleNamespace(id="terminal-tab-tab-1", tab_id="tab-1")
    snapshot = {
        "questions": [{"id": "q1", "prompt": "Pick", "options": [{"id": "A"}]}],
        "kind": "ask_question",
        "mode": mode,
        "run_epoch": 1,
        "incarnation": "goal-question",
    }
    tailer = SimpleNamespace(
        question_snapshot=lambda turn, call: (
            snapshot if (turn, call) == ("initial-turn", "call-q") else None
        )
    )
    monkeypatch.setattr(answers, "context", lambda sid: (session, stream_manager, tailer))

    async def no_submit(*args):
        pass

    async def evidence(item):
        return InboxEvidence("absent")

    inbox = ChatMessageInbox(
        tmp_path / "question-inbox.json",
        lambda tab: InboxTarget("goal"),
        no_submit,
        evidence,
    )
    inbox.answer_submit = answers.submit
    monkeypatch.setattr(answers, "inbox", lambda: inbox)
    return inbox, snapshot


def test_active_goal_accepts_only_pending_question_answer(goal_client, monkeypatch, tmp_path):
    monkeypatch.setattr("claude_hub.services.goal_run.get_goal_manager", goal_api.get_goal_manager)
    goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Finish it", "client_request_id": "create"},
    )
    answered = []

    async def answer(session, text, expected_turn_id, *, expected_call_id=None):
        assert expected_call_id == "call-q"
        answered.append(expected_turn_id)
        return len(answered) == 1

    monkeypatch.setattr(
        stream_api,
        "_get_tab_tailer_manager",
        lambda: SimpleNamespace(
            answer_pending_question=answer,
            accepts_question_followup=lambda *args, **kwargs: _return_false(),
        ),
    )
    inbox, snapshot = _attach_exact_question_owner(
        monkeypatch, tmp_path, stream_api._get_tab_tailer_manager(), "native"
    )
    payload = {
        "text": '{"type":"ask_question_response","answers":[{"questionId":"q1","selected":["A"]}]}',
        "client_turn_id": "answer",
        "question_turn_id": "initial-turn",
        "question_call_id": "call-q",
    }
    url = "/api/workspaces/tabs/tab-1/stream/send"
    receipt = goal_client.post(url, json=payload)
    assert receipt.status_code == 200, receipt.text
    asyncio.run(inbox.pump_answer(receipt.json()["receipt"]["message_id"]))
    assert answered == ["initial-turn"]
    assert goal_client.post(url, json=payload).status_code == 200  # same answer is idempotent
    payload["question_call_id"] = "stale-call"
    assert goal_client.post(url, json=payload).status_code == 409
    assert answered == ["initial-turn"]


def test_goal_resume_rejects_plan_and_defers_while_chat_turn_runs(goal_client, monkeypatch):
    session = SimpleNamespace(id="terminal-tab-tab-1", chat_mode="plan")
    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda tab_id: session)
    body = {"objective": "Finish it", "client_request_id": "create"}
    assert goal_client.post("/api/tabs/tab-1/goal", json=body).status_code == 409
    session.chat_mode = "default"
    goal = goal_client.post("/api/tabs/tab-1/goal", json=body).json()
    goal_client.post(f"/api/goals/{goal['id']}/pause", json={"client_request_id": "pause"})
    session.chat_mode = "plan"
    url = f"/api/goals/{goal['id']}/resume"
    assert goal_client.post(url, json={"client_request_id": "resume"}).status_code == 409
    assert goal_client.get(f"/api/goals/{goal['id']}").json()["status"] == "paused"
    session.chat_mode = "default"
    monkeypatch.setattr(
        stream_api,
        "_get_tab_tailer_manager",
        lambda: SimpleNamespace(turn_in_flight=lambda session: _return_true()),
    )
    deferred = goal_client.post(url, json={"client_request_id": "resume"})
    assert deferred.status_code == 200, deferred.text
    assert deferred.json()["status"] == "active"
    assert deferred.json()["dispatch_state"] == "idle"
    assert deferred.json()["resume_after_turn"] is True


def test_goal_resume_releases_when_chat_turn_ends_during_deferral(goal_client, monkeypatch):
    goal = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Finish it", "client_request_id": "create"},
    ).json()
    goal_client.post(f"/api/goals/{goal['id']}/pause", json={"client_request_id": "pause"})
    in_flight = iter([True, False])

    async def turn_in_flight(session):
        return next(in_flight)

    monkeypatch.setattr(
        stream_api,
        "_get_tab_tailer_manager",
        lambda: SimpleNamespace(turn_in_flight=turn_in_flight),
    )
    resumed = goal_client.post(
        f"/api/goals/{goal['id']}/resume", json={"client_request_id": "resume"}
    ).json()
    assert resumed["resume_after_turn"] is False
    assert resumed["dispatch_state"] == "dispatched"


def test_second_resume_during_deferral_waits_for_the_turn_or_releases_it(goal_client, monkeypatch):
    goal = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Finish it", "client_request_id": "create"},
    ).json()
    goal_client.post(f"/api/goals/{goal['id']}/pause", json={"client_request_id": "pause"})
    in_flight = {"value": True}

    async def turn_in_flight(session):
        return in_flight["value"]

    monkeypatch.setattr(
        stream_api,
        "_get_tab_tailer_manager",
        lambda: SimpleNamespace(turn_in_flight=turn_in_flight),
    )
    url = f"/api/goals/{goal['id']}/resume"
    assert goal_client.post(url, json={"client_request_id": "resume-1"}).json()["resume_after_turn"]

    stale = goal_client.post(url, json={"client_request_id": "resume-2"})
    assert stale.status_code == 200, stale.text
    assert stale.json()["status"] == "active"
    assert stale.json()["resume_after_turn"] is True
    assert stale.json()["dispatch_state"] == "idle"

    in_flight["value"] = False
    released = goal_client.post(url, json={"client_request_id": "resume-3"}).json()
    assert released["resume_after_turn"] is False
    assert released["dispatch_state"] == "dispatched"


def _steerable_goal(monkeypatch, tmp_path, **stream_methods):
    """Use the real Goal transport callback with a recorded native send."""
    manager = GoalRunController(
        GoalRunStore(tmp_path / "steer-goals.json"), goal_api._dispatch_goal_turn
    )
    monkeypatch.setattr(goal_api, "get_goal_manager", lambda: manager)
    monkeypatch.setattr("claude_hub.services.goal_run.get_goal_manager", lambda: manager)
    resolved: list[str] = []

    async def resolve(session, text, **kwargs):
        resolved.append(text)

    stream_manager = SimpleNamespace(
        turn_in_flight=lambda session: _return_false(),
        answer_pending_question=lambda *args, **kwargs: _return_false(),
        accepts_question_followup=lambda *args, **kwargs: _return_false(),
        resolve_answered_questions=resolve,
    )
    for name, value in stream_methods.items():
        setattr(stream_manager, name, value)
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: stream_manager)
    sent: list[tuple[stream_api.AgentStreamSendRequest, dict[str, object]]] = []

    async def send(session, payload, manager_arg, **kwargs):
        sent.append((payload, kwargs))

    monkeypatch.setattr(stream_api, "_send_to_native", send)
    return manager, sent, resolved


IMAGE = {
    "filename": "reference.png",
    "mime_type": "image/png",
    "data_url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX1sAAAAASUVORK5CYII=",
    "preview_is_original": True,
}


def test_goal_create_and_steer_send_original_images_without_snapshot_blobs(
    goal_client, monkeypatch, tmp_path
):
    manager, sent, resolved = _steerable_goal(monkeypatch, tmp_path)

    async def capabilities(*args):
        return SimpleNamespace(supports_images=True)

    monkeypatch.setattr(stream_api, "_capabilities_for", capabilities)
    body = {
        "objective": "Use the reference",
        "client_request_id": "images",
        "attachments": [IMAGE],
    }
    created = goal_client.post("/api/tabs/tab-1/goal", json=body)
    assert created.status_code == 201, created.text
    goal = created.json()
    assert sent[-1][0].attachments[0].data_url == IMAGE["data_url"]
    assert goal["pending_image_count"] == 0
    assert goal_client.post("/api/tabs/tab-1/goal", json=body).json()["id"] == goal["id"]
    assert len(sent) == 1

    result = goal_client.post(
        "/api/workspaces/tabs/tab-1/stream/send",
        json={
            "text": "",
            "client_turn_id": "image-steer",
            "delivery": "steer",
            "attachments": [IMAGE],
        },
    )
    assert result.status_code == 200, result.text
    assert sent[-1][0].attachments[0].data_url == IMAGE["data_url"]
    assert sent[-1][0].delivery == "steer"
    assert resolved == []  # Images never accidentally answer a pending provider question.
    current = manager.get(goal["id"])
    assert current.status == GoalRunStatus.ACTIVE
    assert current.current_turn_id == "image-steer"
    assert "data:image" not in json.dumps(read_document(tmp_path / "steer-goals.json"))

    edit = goal_client.patch(
        f'/api/goals/{goal["id"]}/objective',
        json={
            "objective": "Updated outcome",
            "client_request_id": "edit-objective",
        },
    )
    assert edit.status_code == 200, edit.text
    assert edit.json()["objective"] == "Updated outcome"
    assert len(sent) == 2


def test_interrupted_goal_images_require_reattachment_after_restart(
    goal_client, monkeypatch, tmp_path
):
    manager, sent, _ = _steerable_goal(monkeypatch, tmp_path)

    async def capabilities(*args):
        return SimpleNamespace(supports_images=True)

    async def fail(*args, **kwargs):
        raise RuntimeError("acceptance unknown")

    monkeypatch.setattr(stream_api, "_capabilities_for", capabilities)
    monkeypatch.setattr(stream_api, "_send_to_native", fail)
    result = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={
            "objective": "Use image",
            "client_request_id": "interrupted",
            "attachments": [IMAGE],
        },
    )
    assert result.status_code == 503
    current = manager.current("tab-1")
    assert current.pending_image_count == 1
    assert "data:image" not in json.dumps(read_document(tmp_path / "steer-goals.json"))
    cold = GoalRunController(GoalRunStore(tmp_path / "steer-goals.json"))
    from claude_hub.services.goal_run.images import pending_goal_images

    with pytest.raises(ValueError, match="Reattach"):
        pending_goal_images(cold.get(current.id))
    resume = goal_client.post(
        f"/api/goals/{current.id}/resume", json={"client_request_id": "resume"}
    )
    assert resume.status_code == 409
    assert "Reattach" in resume.text
    assert not sent

    async def recovered_send(session, payload, manager_arg, **kwargs):
        sent.append((payload, kwargs))

    monkeypatch.setattr(stream_api, "_send_to_native", recovered_send)
    recovered = goal_client.post(
        "/api/workspaces/tabs/tab-1/stream/send",
        json={
            "text": "Continue using this image",
            "client_turn_id": "explicit-recovery",
            "delivery": "steer",
            "attachments": [IMAGE],
        },
    )
    assert recovered.status_code == 200, recovered.text
    assert manager.current("tab-1").id == current.id
    assert manager.current("tab-1").status == GoalRunStatus.ACTIVE
    assert manager.current("tab-1").pending_image_count == 0
    assert len(sent) == 1
    assert sent[0][0].attachments[0].data_url == IMAGE["data_url"]


def test_goal_question_followup_becomes_next_goal_turn(goal_client, monkeypatch, tmp_path):
    manager, sent, resolved = _steerable_goal(
        monkeypatch,
        tmp_path,
        accepts_question_followup=lambda *args, **kwargs: _return_true(),
    )
    goal = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Finish it", "client_request_id": "create"},
    ).json()
    answer = '{"type":"ask_question_response","answers":[{"questionId":"q1","selected":["A"]}]}'
    url = "/api/workspaces/tabs/tab-1/stream/send"
    body = {
        "text": answer,
        "client_turn_id": "answer",
        "question_turn_id": "initial-turn",
        "question_call_id": "call-q",
    }
    inbox, _ = _attach_exact_question_owner(
        monkeypatch, tmp_path, stream_api._get_tab_tailer_manager(), "followup"
    )
    result = goal_client.post(url, json=body)
    assert result.status_code == 200, result.text
    asyncio.run(inbox.pump_answer(result.json()["receipt"]["message_id"]))
    payload, kwargs = sent[-1]
    assert payload.client_turn_id == result.json()["receipt"]["turn_id"]
    assert payload.delivery == "steer"
    canonical = inbox.messages[result.json()["receipt"]["message_id"]].message
    assert json.loads(canonical) == json.loads(answer)
    assert canonical in payload.text
    assert kwargs["visible_text"] == canonical
    assert kwargs["turn_metadata"] == {
        "origin": "goal",
        "protocol": "goal-continuation-v1",
    }
    assert resolved and all(text == canonical for text in resolved)
    current = manager.get(goal["id"])
    assert current.status == GoalRunStatus.ACTIVE
    assert current.current_turn_id == result.json()["receipt"]["turn_id"]
    assert current.pending_input is None
    # A retried POST replays the steer without delivering it twice.
    assert goal_client.post(url, json=body).status_code == 200
    assert len(sent) == 2


def test_active_goal_steer_and_blocked_reply_route_into_goal(goal_client, monkeypatch, tmp_path):
    manager, sent, resolved = _steerable_goal(monkeypatch, tmp_path)
    goal = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Finish it", "client_request_id": "create"},
    ).json()
    url = "/api/workspaces/tabs/tab-1/stream/send"
    # Plain Enter while a Goal is active is still refused by the backend.
    plain = goal_client.post(url, json={"text": "later", "client_turn_id": "plain"})
    assert plain.status_code == 409
    image = goal_client.post(
        url,
        json={
            "text": "look",
            "client_turn_id": "image",
            "delivery": "steer",
            "attachments": [
                {
                    "filename": "a.png",
                    "mime_type": "image/png",
                    "data_url": "data:image/png;base64,AA==",
                }
            ],
        },
    )
    assert image.status_code == 400
    assert manager.get(goal["id"]).current_turn_id == goal["current_turn_id"]
    oversized = goal_client.post(
        url, json={"text": "x" * 32_001, "client_turn_id": "huge", "delivery": "steer"}
    )
    assert oversized.status_code == 422
    assert resolved == []
    assert manager.get(goal["id"]).pending_input is None

    steer = goal_client.post(
        url,
        json={
            "text": "Prefer option B",
            "client_turn_id": "steer-1",
            "delivery": "steer",
        },
    )
    assert steer.status_code == 200, steer.text
    assert sent[-1][0].delivery == "steer"
    assert "Prefer option B" in sent[-1][0].text
    assert manager.get(goal["id"]).current_turn_id == "steer-1"

    blocked = manager.get(goal["id"])
    blocked.status = GoalRunStatus.BLOCKED
    blocked.current_turn_id = None
    blocked.dispatch_state = GoalDispatchState.IDLE
    manager.store.put(blocked)
    reply = goal_client.post(url, json={"text": "Use staging", "client_turn_id": "reply"})
    assert reply.status_code == 200, reply.text
    assert sent[-1][1]["visible_text"] == "Use staging"
    current = manager.get(goal["id"])
    assert current.status == GoalRunStatus.ACTIVE
    assert current.current_turn_id == "reply"


def test_blocked_goal_reply_waits_for_running_chat_turn(goal_client, monkeypatch, tmp_path):
    manager, sent, _ = _steerable_goal(
        monkeypatch, tmp_path, turn_in_flight=lambda session: _return_true()
    )
    goal = manager.create("tab-1", GoalRunCreate(objective="Finish it", client_request_id="c"))
    goal.status = GoalRunStatus.BLOCKED
    manager.store.put(goal)
    url = "/api/workspaces/tabs/tab-1/stream/send"
    busy = goal_client.post(url, json={"text": "Use staging", "client_turn_id": "reply"})
    assert busy.status_code == 409
    assert busy.headers["X-Claude-Hub-Error-Reason"] == "chat_busy"
    assert sent == []


def test_failed_goal_steer_reports_error_and_keeps_input(goal_client, monkeypatch, tmp_path):
    manager, sent, _ = _steerable_goal(monkeypatch, tmp_path)
    goal = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Finish it", "client_request_id": "create"},
    ).json()

    async def broken_send(session, payload, manager_arg, **kwargs):
        raise RuntimeError("transport offline")

    monkeypatch.setattr(stream_api, "_send_to_native", broken_send)
    result = goal_client.post(
        "/api/workspaces/tabs/tab-1/stream/send",
        json={"text": "Keep me", "client_turn_id": "steer-1", "delivery": "steer"},
    )
    assert result.status_code == 503
    assert "transport offline" in result.json()["detail"]
    current = manager.get(goal["id"])
    assert current.status == GoalRunStatus.PAUSED
    assert current.pending_input == "Keep me"


def test_only_hub_goal_turns_enable_goal_protocol_handling(goal_client, monkeypatch, tmp_path):
    manager, sent, _ = _steerable_goal(monkeypatch, tmp_path)
    url = "/api/workspaces/tabs/tab-1/stream/send"
    assert goal_client.post(url, json={"text": "hi", "client_turn_id": "before"}).status_code == 200
    assert sent[-1][1]["turn_metadata"] == {"origin": "web"}
    goal = goal_client.post(
        "/api/tabs/tab-1/goal",
        json={"objective": "Finish it", "client_request_id": "create"},
    ).json()
    assert sent[-1][1]["turn_metadata"] == {
        "origin": "goal",
        "protocol": "goal-continuation-v1",
    }
    goal_client.post(f"/api/goals/{goal['id']}/pause", json={"client_request_id": "pause"})
    assert (
        goal_client.post(url, json={"text": "while paused", "client_turn_id": "paused"}).status_code
        == 200
    )
    assert sent[-1][1]["turn_metadata"] == {"origin": "web"}
    goal_client.post(f"/api/goals/{goal['id']}/clear", json={"client_request_id": "clear"})
    assert (
        goal_client.post(url, json={"text": "next", "client_turn_id": "after"}).status_code == 200
    )
    assert sent[-1][0].delivery == "normal"
    assert sent[-1][1]["turn_metadata"] == {"origin": "web"}


@pytest.mark.asyncio
async def test_goal_read_waits_for_in_progress_admission(goal_client, monkeypatch, tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def dispatch(goal, prompt):
        entered.set()
        await release.wait()
        return goal.pending_step_id

    manager = GoalRunController(GoalRunStore(tmp_path / "consistent-read.json"), dispatch)
    monkeypatch.setattr(goal_api, "get_goal_manager", lambda: manager)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        create = asyncio.create_task(
            client.post(
                "/api/tabs/read-serialization/goal",
                json={
                    "objective": "Consistent state",
                    "client_request_id": "create-read",
                },
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        read = asyncio.create_task(client.get("/api/tabs/read-serialization/goal/current"))
        await asyncio.sleep(0)
        assert not read.done(), "GET must not expose a transient pending dispatch"
        release.set()
        created, observed = await asyncio.gather(create, read)
        assert created.status_code == 201
        assert observed.status_code == 200
        assert observed.json()["dispatch_state"] == "dispatched"
        assert observed.json()["current_turn_id"] == created.json()["current_turn_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["PASS", "BLOCK", "ERROR"])
async def test_review_steer_api_retains_images_across_request_contexts(
    goal_client, monkeypatch, tmp_path, verdict
):
    from claude_hub.services.goal_run import StrictReviewOutcome
    from claude_hub.services.goal_run.images import pending_goal_images

    manager, sent, _ = _steerable_goal(monkeypatch, tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    async def review(goal, text, number):
        started.set()
        await release.wait()
        if verdict == "ERROR":
            raise RuntimeError("reviewer connection failed")
        return StrictReviewOutcome(verdict, "Reviewed candidate", [], "test-reviewer")

    async def capabilities(*args):
        return SimpleNamespace(supports_images=True)

    manager.set_strict_reviewer_callback(review)
    monkeypatch.setattr(stream_api, "_capabilities_for", capabilities)
    goal = await manager.create_and_start(
        "tab-1",
        GoalRunCreate(objective="Verify images", client_request_id="new", strict_review=True),
    )
    completion = asyncio.create_task(
        manager.on_turn_completed(
            "tab-1",
            goal.current_turn_id,
            "completed",
            '<goal-status state="complete">Verified</goal-status>',
        )
    )
    await asyncio.wait_for(started.wait(), 5)
    second_image = {
        **IMAGE,
        "filename": "second.png",
        "preview_is_original": False,
        "preview_data_url": IMAGE["data_url"],
    }
    bodies = [
        {
            "text": "First instruction",
            "attachments": [IMAGE],
            "client_turn_id": "queued-one",
            "delivery": "steer",
        },
        {
            "text": "",
            "attachments": [second_image],
            "client_turn_id": "queued-two",
            "delivery": "steer",
        },
        {
            "text": "Third instruction",
            "client_turn_id": "queued-three",
            "delivery": "steer",
        },
    ]
    url = "/api/workspaces/tabs/tab-1/stream/send"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for body in bodies:
                response = await client.post(url, json=body)
                assert response.status_code == 200, response.text
                assert response.json()["goal_review_steer_accepted"] == body["client_turn_id"]
                assert response.headers["X-Claude-Hub-Goal-Review-Steer-Accepted"] == "true"
                assert (await client.post(url, json=body)).status_code == 200
            saved = manager.get(goal.id)
            assert saved.review_steer_turn_ids == [
                "queued-one",
                "queued-two",
                "queued-three",
            ]
            assert saved.pending_image_count == 2
            assert len(sent) == 1
            assert not completion.done()
            assert "data:image" not in json.dumps(read_document(tmp_path / "steer-goals.json"))
            # The request context has ended; another task cannot consume these
            # images until the controller explicitly scopes delayed dispatch.
            with pytest.raises(ValueError, match="Reattach"):
                pending_goal_images(saved)
            conflict = await client.post(url, json={**bodies[0], "text": "Changed retry"})
            assert conflict.status_code == 409
            too_many = await client.post(
                url,
                json={
                    **bodies[0],
                    "client_turn_id": "overflow",
                    "attachments": [IMAGE] * 9,
                },
            )
            assert too_many.status_code == 422
            assert manager.get(goal.id).pending_image_count == 2
            release.set()
            settled = await asyncio.wait_for(completion, 5)
            assert settled.status == GoalRunStatus.ACTIVE
            assert len(sent) == 2
            payload, metadata = sent[-1]
            assert [image.model_dump() for image in payload.attachments] == [
                IMAGE | {"preview_data_url": None},
                second_image,
            ]
            assert "First instruction" in payload.text and "Third instruction" in payload.text
            assert (
                "Reviewed candidate" in payload.text
                if verdict != "ERROR"
                else "reviewer connection failed" in payload.text
            )
            assert manager._review_steer_images == {}
            # Receipts remain replayable even though the combined worker has a
            # new turn id, and after Clear/replacement changes the current Goal.
            for body in bodies:
                assert (await client.post(url, json=body)).status_code == 200
            assert len(sent) == 2
            await manager.clear(goal.id, "clear")
            for body in bodies:
                receipt = await client.post(url, json=body)
                assert receipt.status_code == 200
                assert receipt.json()["goal_review_steer_accepted"] == body["client_turn_id"]
            assert len(sent) == 2
            replacement = await manager.create_and_start(
                "tab-1",
                GoalRunCreate(objective="New owner", client_request_id="replacement"),
            )
            for body in bodies:
                assert (await client.post(url, json=body)).status_code == 200
            conflict = await client.post(url, json={**bodies[0], "text": "Changed retry"})
            assert conflict.status_code == 409
            assert len(sent) == 3
            assert manager.current("tab-1").id == replacement.id
    finally:
        release.set()
        await completion


def test_cross_review_settings_api(goal_client, monkeypatch, tmp_path):
    from claude_hub.services import cross_review_settings

    monkeypatch.setattr(cross_review_settings, "resolve_runtime_home", lambda: tmp_path)
    response = goal_client.get("/api/goals/cross-review-settings")
    assert response.status_code == 200
    settings = response.json()["settings"]
    providers = {item["provider"]: item for item in response.json()["providers"]}
    assert "ultra" in providers["codex"]["effort_options"]
    assert providers["claude"]["effort_options"] == []
    support = {item["provider"]: item["supports_effort"] for item in response.json()["providers"]}
    assert support == {
        "maso": True,
        "codex": True,
        "claude": False,
        "cursor": True,
        "traex": True,
        "antigravity": False,
    }
    assert settings == {
        "preferred_candidates": [],
        "lightweight_candidates": [],
        "quota_reserve_percent": 15,
        "push_remote_branch": False,
        "default_preset": "cross_review_slim",
    }
    settings["preferred_candidates"] = [
        {"provider": "codex", "model": "model-alpha", "effort": "high"}
    ]
    settings["push_remote_branch"] = True
    assert goal_client.put("/api/subagents/settings", json=settings).status_code == 200
    assert goal_client.get("/api/subagents/settings").json()["settings"] == settings
    assert goal_client.get("/api/goals/cross-review-settings").json()["settings"] == settings
    legacy_payload = {
        "default_preset": "readonly_brief",
        "review_mode": "dual",
        "preferred_candidates": [
            {"provider": "claude", "model": "claude-sonnet-4-6", "effort": None}
        ],
        "push_remote_branch": True,
    }
    res = goal_client.put("/api/goals/cross-review-settings", json=legacy_payload)
    assert res.status_code == 200
    assert res.json()["settings"] == {
        "preferred_candidates": [
            {"provider": "claude", "model": "claude-sonnet-4-6", "effort": None}
        ],
        "lightweight_candidates": [],
        "quota_reserve_percent": 15,
        "push_remote_branch": False,
        "default_preset": "readonly_brief",
    }
    # Narrow PATCH updates push_remote_branch / default_preset without overwriting preferred_candidates (R2),
    # and a push-only PATCH against saved readonly_brief preserves readonly_brief / push_remote_branch=False (S1).
    two_candidates = [
        {"provider": "codex", "model": "model-alpha", "effort": "ultra"},
        {"provider": "claude", "model": "claude-sonnet-4-6", "effort": None},
    ]
    assert (
        goal_client.put(
            "/api/subagents/settings",
            json={
                "preferred_candidates": two_candidates,
                "push_remote_branch": False,
                "default_preset": "readonly_brief",
            },
        ).status_code
        == 200
    )
    stale_push_patch = goal_client.patch(
        "/api/goals/cross-review-settings",
        json={"push_remote_branch": True},
    )
    assert stale_push_patch.status_code == 200
    assert stale_push_patch.json()["settings"] == {
        "preferred_candidates": two_candidates,
        "lightweight_candidates": [],
        "quota_reserve_percent": 15,
        "push_remote_branch": False,
        "default_preset": "readonly_brief",
    }
    assert goal_client.get("/api/subagents/settings").json()["settings"] == {
        "preferred_candidates": two_candidates,
        "lightweight_candidates": [],
        "quota_reserve_percent": 15,
        "push_remote_branch": False,
        "default_preset": "readonly_brief",
    }
    assert cross_review_settings.read_subagent_settings().model_dump(mode="json") == {
        "preferred_candidates": two_candidates,
        "lightweight_candidates": [],
        "quota_reserve_percent": 15,
        "push_remote_branch": False,
        "default_preset": "readonly_brief",
    }
    patched_mode = goal_client.patch(
        "/api/goals/cross-review-settings",
        json={"default_preset": "cross_review_slim"},
    )
    assert patched_mode.status_code == 200
    assert patched_mode.json()["settings"] == {
        "preferred_candidates": two_candidates,
        "lightweight_candidates": [],
        "quota_reserve_percent": 15,
        "push_remote_branch": False,
        "default_preset": "cross_review_slim",
    }
    patched_push = goal_client.patch(
        "/api/goals/cross-review-settings",
        json={"push_remote_branch": True},
    )
    assert patched_push.status_code == 200
    assert patched_push.json()["settings"] == {
        "preferred_candidates": two_candidates,
        "lightweight_candidates": [],
        "quota_reserve_percent": 15,
        "push_remote_branch": True,
        "default_preset": "cross_review_slim",
    }


def test_model_catalog_preserves_live_efforts_and_quota(goal_client, monkeypatch, tmp_path):
    from claude_hub.models import ProviderQuota, QuotaLimit, StreamModelOption
    from claude_hub.services import cross_review_settings
    from claude_hub.services.agent_stream import native
    from claude_hub.services.agent_stream.providers.contracts import ModelCatalog

    monkeypatch.setattr(cross_review_settings, "resolve_runtime_home", lambda: tmp_path)
    monkeypatch.setenv("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS", "1")
    settings = cross_review_settings.SubagentPrioritySettings(
        quota_reserve_percent=25,
        lightweight_candidates=[{"provider": "maso", "model": "model-flash", "effort": "high"}],
    )
    cross_review_settings.write_subagent_settings(settings)

    def option(model_id, variant):
        return StreamModelOption.model_validate(
            {
                "id": model_id,
                "label": "Model Alpha",
                "description": "Live catalog entry",
                "provider_model_id": model_id,
                "default_reasoning_effort": "high",
                "supported_reasoning_efforts": [
                    {"id": "high", "label": "High", "provider_model_id": variant}
                ],
            }
        )

    options = {
        "maso": option("model-alpha", "model-alpha_reasoning_high"),
        "cursor": option("model-beta", "model-beta-high"),
        "codex": option("gpt-5.4", None),
    }
    codex_envs = []

    async def discover(env):
        return "http://127.0.0.1:9999", [options["maso"]], "model-alpha"

    def codex_catalog(env):
        codex_envs.append(env)
        return [options["codex"]]

    async def cli_catalog(provider):
        return ModelCatalog([options[provider]] if provider in options else [])

    async def quotas():
        return {
            "maso": ProviderQuota(
                provider="maso",
                available=True,
                state="within",
                enforcing=True,
                limits=[
                    QuotaLimit(
                        scope="endpoint-1",
                        label="model-alpha",
                        state="within",
                        used_percent=26,
                        remaining_percent=74,
                        resets_at="2026-01-01T00:00:00Z",
                    )
                ],
            ),
            "codex": ProviderQuota(
                provider="codex", available=True, state="near", stale=True, enforcing=True
            ),
        }

    monkeypatch.setattr(goal_api, "discover_maso_service", discover)
    monkeypatch.setattr(goal_api, "read_cached_quota_map", quotas)
    monkeypatch.setattr(native, "_codex_model_options", codex_catalog)
    monkeypatch.setattr(native, "model_catalog_for", cli_catalog)
    response = goal_client.get("/api/models/catalog")
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"providers", "quota_reserve_percent"}
    assert payload["quota_reserve_percent"] == 25
    assert codex_envs == [{}]
    providers = {item["provider"]: item for item in payload["providers"]}
    assert list(providers) == ["maso", "codex", "claude", "cursor", "traex", "antigravity"]
    for provider, model_option in options.items():
        entry = providers[provider]
        assert entry["models"] == [model_option.id]
        assert entry["model_options"] == [model_option.model_dump(mode="json")]
        assert entry["supports_effort"] is True
        assert "high" in entry["effort_options"]
    assert providers["maso"]["effort_mode"] == "model_variants"
    assert providers["cursor"]["effort_mode"] == "model_id_suffix"
    assert providers["codex"]["effort_mode"] == "env_key"
    assert providers["maso"]["model_env_key"] == "MASO_MODEL"
    assert providers["cursor"]["model_env_key"] == "CURSOR_MODEL"
    assert providers["maso"]["effort_env_key"] is None
    assert providers["codex"]["effort_env_key"] == "CODEX_REASONING_EFFORT"
    assert providers["maso"]["quota_summary"] == {
        "state": "within",
        "available": True,
        "stale": False,
        "enforcing": True,
        "limits": [
            {
                "scope": "endpoint-1",
                "label": "model-alpha",
                "state": "within",
                "used_percent": 26,
                "remaining_percent": 74,
                "used": 26,
                "remaining": 74,
                "resets_at": "2026-01-01T00:00:00Z",
            }
        ],
    }
    assert providers["traex"]["quota_summary"] == providers["codex"]["quota_summary"]
    assert providers["codex"]["quota_summary"]["stale"] is True
    assert providers["claude"]["quota_summary"] == {
        "state": "unknown",
        "available": False,
        "stale": False,
        "enforcing": None,
        "limits": [],
    }
    for url in ("/api/subagents/settings", "/api/goals/cross-review-settings"):
        assert goal_client.get(url).json()["providers"] == payload["providers"]
    patched = goal_client.patch("/api/subagents/settings", json={"push_remote_branch": True})
    assert patched.status_code == 200
    assert patched.json()["settings"]["quota_reserve_percent"] == 25
    assert patched.json()["settings"]["lightweight_candidates"] == [
        {"provider": "maso", "model": "model-flash", "effort": "high"}
    ]


@pytest.mark.parametrize("probe_enabled", [False, True])
def test_model_catalog_has_safe_offline_fallbacks(
    goal_client, monkeypatch, tmp_path, probe_enabled
):
    from claude_hub.models import StreamModelOption
    from claude_hub.services import cross_review_settings
    from claude_hub.services.agent_stream import native

    monkeypatch.setattr(cross_review_settings, "resolve_runtime_home", lambda: tmp_path)
    monkeypatch.setenv(
        "CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS", "1" if probe_enabled else "0"
    )
    calls = []

    def fallback(provider):
        ids = ["model-alpha", "model-alpha-high"] if provider == "cursor" else ["model-alpha"]
        return [StreamModelOption(id=model, label=model) for model in ids]

    def unavailable(*args):
        calls.append(args)
        raise TimeoutError("Catalog unavailable")

    async def unavailable_async(*args):
        unavailable(*args)

    async def empty_quotas():
        return {}

    monkeypatch.setattr(goal_api, "read_cached_quota_map", empty_quotas)

    monkeypatch.setattr(native, "_static_options", fallback)
    monkeypatch.setattr(native, "_codex_model_options", unavailable)
    monkeypatch.setattr(native, "model_catalog_for", unavailable_async)
    monkeypatch.setattr(goal_api, "discover_maso_service", unavailable_async)
    response = goal_client.get("/api/models/catalog")
    assert response.status_code == 200
    assert bool(calls) is probe_enabled
    assert response.json()["quota_reserve_percent"] == 15
    providers = {item["provider"]: item for item in response.json()["providers"]}
    for entry in providers.values():
        assert entry["models"]
        assert [item["id"] for item in entry["model_options"]] == entry["models"]
    assert providers["cursor"]["effort_options"] == ["high", "medium"]
    assert any(
        option["supported_reasoning_efforts"]
        and option["supported_reasoning_efforts"][0]["provider_model_id"] == "model-alpha-high"
        for option in providers["cursor"]["model_options"]
    )
    assert providers["antigravity"]["supports_effort"] is False
    assert providers["antigravity"]["effort_mode"] == "none"
    assert providers["antigravity"]["effort_options"] == []


@pytest.mark.asyncio
async def test_cross_review_settings_never_blocks_on_slow_probes_and_uses_warm_cache(
    monkeypatch, tmp_path
):
    import time

    from claude_hub.models import ProviderQuota, QuotaLimit, StreamModelOption
    from claude_hub.services import cross_review_settings, provider_quota, provider_quota_cache
    from claude_hub.services.agent_stream import native

    monkeypatch.setattr(cross_review_settings, "resolve_runtime_home", lambda: tmp_path)
    monkeypatch.setenv("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS", "1")
    goal_api.reset_provider_catalog_cache()
    monkeypatch.setattr(native, "_models_cache", {})
    monkeypatch.setattr(native, "_models_refresh_tasks", {})
    monkeypatch.setattr(provider_quota_cache, "_QUOTA_CACHE", {})
    monkeypatch.setattr(provider_quota_cache, "_QUOTA_IN_FLIGHT", {})

    saved = cross_review_settings.SubagentPrioritySettings(
        preferred_candidates=[{"provider": "maso", "model": "model-alpha", "effort": "high"}],
        quota_reserve_percent=20,
        push_remote_branch=True,
    )
    cross_review_settings.write_subagent_settings(saved)

    probe_release = asyncio.Event()
    maso_started = asyncio.Event()
    cursor_started = asyncio.Event()

    maso_live = StreamModelOption(id="maso-live-1", label="MASO Live")
    cursor_live = StreamModelOption(id="cursor-live-1", label="Cursor Live")

    async def slow_maso(_env):
        maso_started.set()
        await probe_release.wait()
        return "http://127.0.0.1:11004", [maso_live], "maso-live-1"

    async def slow_cursor():
        cursor_started.set()
        await probe_release.wait()
        return [cursor_live], False

    async def slow_antigravity():
        await probe_release.wait()
        return [StreamModelOption(id="agy-live-1", label="Agy Live")], False

    async def slow_quota(_provider, _refresh):
        await probe_release.wait()
        return ProviderQuota(
            provider="maso",
            available=True,
            state="within",
            enforcing=True,
            limits=[
                QuotaLimit(
                    scope="ep-live",
                    label="maso-live-1",
                    state="within",
                    used_percent=10,
                    remaining_percent=90,
                )
            ],
        )

    monkeypatch.setattr(goal_api, "discover_maso_service", slow_maso)
    monkeypatch.setattr(native, "_probe_cursor_models", slow_cursor)
    monkeypatch.setattr(native, "_probe_antigravity_models", slow_antigravity)
    monkeypatch.setattr(native, "_codex_model_options", lambda _env: [])
    monkeypatch.setattr(provider_quota_cache, "_run_quota_probe", slow_quota)

    user = User(open_id="local", name="Local", email="local@example.test")
    try:
        # 1. Cold GET returns immediately without waiting for slow probes and persists exact settings.
        t0 = time.perf_counter()
        cold_payload = await goal_api.get_cross_review_settings(current_user=user)
        cold_elapsed = time.perf_counter() - t0
        assert cold_elapsed < 0.25, f"cold settings GET blocked for {cold_elapsed:.3f}s"
        assert cold_payload["settings"] == saved

        # 2. PATCH also responds immediately without blocking on slow probes.
        t0 = time.perf_counter()
        patch_payload = await goal_api.patch_cross_review_settings_endpoint(
            cross_review_settings.SubagentPrioritySettingsPatch(push_remote_branch=False),
            current_user=user,
        )
        patch_elapsed = time.perf_counter() - t0
        assert patch_elapsed < 0.25, f"settings PATCH blocked for {patch_elapsed:.3f}s"
        assert patch_payload["settings"].push_remote_branch is False

        # Background probes were scheduled detached and warm the caches once released.
        await asyncio.wait_for(maso_started.wait(), timeout=1.0)
        await asyncio.wait_for(cursor_started.wait(), timeout=1.0)
        probe_release.set()
        for task in list(goal_api._catalog_refresh_tasks.values()):
            await asyncio.wait_for(task, timeout=1.0)
        for task in list(native._models_refresh_tasks.values()):
            await asyncio.wait_for(task, timeout=1.0)

        t0 = time.perf_counter()
        warm_payload = await goal_api.get_cross_review_settings(current_user=user)
        warm_elapsed = time.perf_counter() - t0
        assert warm_elapsed < 0.1
        by_provider = {item["provider"]: item for item in warm_payload["providers"]}
        assert by_provider["maso"]["models"] == ["maso-live-1"]
        assert by_provider["cursor"]["models"] == ["cursor-live-1"]
    finally:
        probe_release.set()
        await goal_api.cancel_provider_catalog_tasks()
        goal_api.reset_provider_catalog_cache()


@pytest.mark.asyncio
async def test_models_catalog_timeout_does_not_cancel_slow_cli_probe(monkeypatch, tmp_path):
    from claude_hub.models import StreamModelOption
    from claude_hub.services import cross_review_settings
    from claude_hub.services.agent_stream import native

    monkeypatch.setattr(cross_review_settings, "resolve_runtime_home", lambda: tmp_path)
    monkeypatch.setenv("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS", "1")
    monkeypatch.setattr(goal_api, "_LIVE_CATALOG_WAIT_SECONDS", 0.05)
    goal_api.reset_provider_catalog_cache()
    monkeypatch.setattr(native, "_models_cache", {})
    monkeypatch.setattr(native, "_models_refresh_tasks", {})

    probe_cancelled = False
    probe_done = asyncio.Event()
    cursor_live = StreamModelOption(id="cursor-shielded-live", label="Cursor Shielded Live")

    async def slow_cursor_probe():
        nonlocal probe_cancelled
        try:
            await asyncio.sleep(0.15)
            probe_done.set()
            return [cursor_live], False
        except asyncio.CancelledError:
            probe_cancelled = True
            raise

    async def empty_quotas():
        return {}

    async def fast_maso(_env):
        return "http://127.0.0.1:11004", [StreamModelOption(id="m1", label="M1")], "m1"

    async def fast_agy():
        return [StreamModelOption(id="a1", label="A1")], False

    monkeypatch.setattr(goal_api, "read_cached_quota_map", empty_quotas)
    monkeypatch.setattr(goal_api, "discover_maso_service", fast_maso)
    monkeypatch.setattr(native, "_probe_cursor_models", slow_cursor_probe)
    monkeypatch.setattr(native, "_probe_antigravity_models", fast_agy)
    monkeypatch.setattr(native, "_codex_model_options", lambda _env: [])

    user = User(open_id="local", name="Local", email="local@example.test")
    try:
        # First call returns after the short wait budget without cancelling the probe.
        first = await goal_api.get_model_catalog(current_user=user)
        assert first["providers"]
        await asyncio.wait_for(probe_done.wait(), timeout=1.0)
        assert probe_cancelled is False

        # Wait a tick so _models_cache stores the result, then settings GET reads it immediately.
        await asyncio.sleep(0.02)
        warm = await goal_api.get_cross_review_settings(current_user=user)
        by_provider = {item["provider"]: item for item in warm["providers"]}
        assert by_provider["cursor"]["models"] == ["cursor-shielded-live"]
    finally:
        await goal_api.cancel_provider_catalog_tasks()
        goal_api.reset_provider_catalog_cache()


@pytest.mark.asyncio
async def test_goal_continuation_turn_absorbs_waiting_hub_subagent_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a Hub agent run --background subagent finishes while a Goal turn is
    running (so its subagent_result is parked in ChatMessageInbox waiting on Goal
    ownership), the next Goal continuation turn (delivery='normal', origin='goal')
    must absorb the subagent_result into effective_text and settle the inbox item."""
    from claude_hub.api.agent_stream import AgentStreamSendRequest
    from claude_hub.api.routes.agent_stream.dispatch import send_to_native
    from claude_hub.services import subagent_parent_notify

    sent_calls: list[tuple[str, str | None, dict[str, object] | None]] = []
    settled_calls: list[tuple[str, list[tuple[str, str | None, str | None]]]] = []

    def fake_peek(
        tab_id: str,
        *,
        active_turn_id: str | None = None,
        active_turn_will_cancel: bool = True,
        user_steered: bool = True,
    ) -> tuple[str, list[tuple[str, str | None, str | None]]]:
        assert tab_id == "tab-goal-sub"
        assert active_turn_will_cancel is False
        assert user_steered is False
        return (
            "[Hub Sub-agent Result]\nSub-agent sa-bg-1 completed: all checks green.\n\n"
            "The Hub sub-agent result(s) above completed during the previous Goal "
            "turn. Incorporate these results as current context while continuing "
            "the active Goal.",
            [("msg-sub-1", "sa-bg-1", "sub-turn-1")],
        )

    async def fake_complete(
        tab_id: str,
        absorbed_targets: list[tuple[str, str | None, str | None]],
    ) -> None:
        settled_calls.append((tab_id, list(absorbed_targets)))

    monkeypatch.setattr(subagent_parent_notify, "peek_subagent_context_for_steer", fake_peek)
    monkeypatch.setattr(
        subagent_parent_notify, "complete_steered_subagent_notifications", fake_complete
    )

    session = SimpleNamespace(
        id="terminal-tab-tab-goal-sub",
        tab_id="tab-goal-sub",
        workspace_id="ws-1",
    )

    async def fake_send_message(
        sess: object,
        text: str,
        images: list[bytes],
        client_turn_id: str,
        *,
        visible_text: str | None = None,
        turn_metadata: dict[str, object] | None = None,
        **kwargs: object,
    ) -> None:
        sent_calls.append((text, visible_text, turn_metadata))

    manager = SimpleNamespace(
        get_tailer=lambda sid: None,
        send_message=fake_send_message,
    )

    bindings = SimpleNamespace(
        is_chat_native=lambda sess: True,
        decode_attachments=lambda atts: ([], []),
    )
    await send_to_native(
        session,  # type: ignore[arg-type]
        AgentStreamSendRequest(
            text="Continue the active Goal.",
            client_turn_id="goal-step-2",
            delivery="normal",
        ),
        manager,  # type: ignore[arg-type]
        bindings,  # type: ignore[arg-type]
        visible_text="Continue active Goal",
        turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
    )

    assert len(sent_calls) == 1
    effective_text, effective_visible, metadata = sent_calls[0]
    assert "Continue the active Goal." in effective_text
    assert "[Hub Sub-agent Result]" in effective_text
    assert "sa-bg-1 completed: all checks green." in effective_text
    assert "The user steered this Chat" not in effective_text
    assert (
        "The Hub sub-agent result(s) above completed during the previous Goal turn."
        in effective_text
    )
    assert effective_visible == "Continue active Goal"
    assert metadata == {"origin": "goal", "protocol": "goal-continuation-v1"}
    assert settled_calls == [("tab-goal-sub", [("msg-sub-1", "sa-bg-1", "sub-turn-1")])]


@pytest.mark.asyncio
async def test_goal_signal_recovery_and_plan_only_turns_do_not_consume_waiting_subagent_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read-only signal_recovery and unapproved plan_first turns must NOT
    consume waiting subagent_result items, and peek_subagent_context_for_steer
    with user_steered=False must return empty when only sibling_status exists."""
    from claude_hub.api.goal_runs import _dispatch_goal_turn
    from claude_hub.models import GoalDispatchState, GoalRun, GoalRunStatus
    from claude_hub.services import subagent_parent_notify

    # 1. Verify peek_subagent_context_for_steer(user_steered=False) returns ("", [])
    #    when there are no absorbed_entries even if a sibling subagent is running.
    monkeypatch.setattr(
        subagent_parent_notify,
        "format_sibling_subagent_status",
        lambda tab_id, exclude_subagent_ids=None: "Still running: sa-running-1 (Explore)",
    )
    ctx_auto, targets_auto = subagent_parent_notify.peek_subagent_context_for_steer(
        "tab-goal-readonly",
        user_steered=False,
    )
    assert ctx_auto == ""
    assert targets_auto == []
    ctx_steer, targets_steer = subagent_parent_notify.peek_subagent_context_for_steer(
        "tab-goal-readonly",
        user_steered=True,
    )
    assert "Still running: sa-running-1" in ctx_steer
    assert "The user steered this Chat." in ctx_steer
    assert targets_steer == []

    # 2. Verify _dispatch_goal_turn skips subagent_result consumption on signal_recovery
    #    and plan_first planning-only turns.
    peek_calls: list[str] = []

    def fail_if_peeked(tab_id: str, **kwargs: object) -> tuple[str, list[object]]:
        peek_calls.append(tab_id)
        return ("SHOULD NOT BE CONSUMED", [("msg-1", "sa-1", "t-1")])

    monkeypatch.setattr(subagent_parent_notify, "peek_subagent_context_for_steer", fail_if_peeked)

    dispatched_meta: list[dict[str, object] | None] = []
    session = SimpleNamespace(
        id="terminal-tab-tab-goal-readonly",
        tab_id="tab-goal-readonly",
        workspace_id="ws-1",
    )

    async def fake_send_message(
        sess: object,
        text: str,
        images: list[bytes],
        client_turn_id: str,
        *,
        turn_metadata: dict[str, object] | None = None,
        **kwargs: object,
    ) -> None:
        dispatched_meta.append(turn_metadata)

    manager = SimpleNamespace(
        active_turn_id=lambda sess: _return_none(),
        get_tailer=lambda sid: None,
        send_message=fake_send_message,
    )
    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda tab_id: session)
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(stream_api._agent_stream_bindings, "is_chat_native", lambda sess: True)

    recovery_goal = GoalRun(
        id="goal-rec-1",
        tab_id="tab-goal-readonly",
        objective="Check recovery",
        status=GoalRunStatus.ACTIVE,
        dispatch_state=GoalDispatchState.PENDING,
        pending_step_id="step-rec-1",
        signal_recovery_attempts=1,
        signal_recovery_text="prior output without signal",
    )
    await _dispatch_goal_turn(
        recovery_goal,
        "Continue the active Goal.\nProtocol recovery only: the previous successful provider turn",
    )
    assert peek_calls == []
    assert dispatched_meta[-1] is not None
    assert dispatched_meta[-1].get("goal_turn_kind") == "signal_recovery"
    assert dispatched_meta[-1].get("skip_subagent_results") is True

    plan_goal = GoalRun(
        id="goal-plan-1",
        tab_id="tab-goal-readonly",
        objective="Plan first",
        status=GoalRunStatus.ACTIVE,
        dispatch_state=GoalDispatchState.PENDING,
        pending_step_id="step-plan-1",
        plan_first=True,
        plan_pending=True,
    )
    await _dispatch_goal_turn(
        plan_goal,
        "Plan the active Goal. Do not start it.\nObjective: Plan first",
    )
    assert peek_calls == []
    assert dispatched_meta[-1] is not None
    assert dispatched_meta[-1].get("goal_turn_kind") == "plan_only"
    assert dispatched_meta[-1].get("skip_subagent_results") is True


async def _return_none():
    return None
