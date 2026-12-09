"""One attempted continuation per eligible Chat interrupted by a planned restart.

The existing restart mailbox owns intent and claims. Provider acceptance cannot
be made atomic with that mailbox: a claimed attempt is never automatically
replayed, including after a crash. No original user prompt or image is resent.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from pydantic import ValidationError

from ..models import (
    TERMINAL_GOAL_STATUSES,
    AgentType,
    GoalDispatchState,
    GoalRun,
    GoalRunStatus,
    SessionKind,
)
from . import service_restart as restart
from .service_restart import ChatContinuation, ChatRecovery

logger = logging.getLogger(__name__)
CONTINUATION_TEXT = "Please continue."
MAX_RECOVERY_AGE_SECONDS = 300
_recovering_workers: set[str] = set()


def resuming_worker(session_id: str | None) -> bool:
    """A startup continuation currently owns the worker's next wake."""
    return session_id is not None and session_id in _recovering_workers


class ContinuationSkipped(RuntimeError):
    pass


def _recovery(operation: Any) -> ChatRecovery | None:
    if not isinstance(operation, dict):
        return None
    try:
        return ChatRecovery.model_validate(operation.get("chat_recovery"))
    except ValidationError:
        return None


def _operation_matches(operation: Any, *, capturing: bool) -> bool:
    if not isinstance(operation, dict) or operation.get("resume_running_chats") is not True:
        return False
    if not isinstance(operation.get("instance_id"), str) or not operation["instance_id"]:
        return False
    if not isinstance(operation.get("id"), str) or not operation["id"]:
        return False
    status = operation.get("status")
    if not isinstance(status, str) or status not in (
        {"restarting"} if capturing else {"restarting", "succeeded"}
    ):
        return False
    same_instance = operation.get("instance_id") == restart.INSTANCE_ID
    return same_instance if capturing else not same_instance


def _config_digest(tab: Any) -> str:
    from .provider_proxy import provider_subprocess_env

    # Include launch identity/configuration, never mutable timestamps, display
    # names or live status. Only its digest is retained, never credentials.
    values = {
        name: getattr(tab, name, None)
        for name in (
            "agent_type",
            "session_kind",
            "chat_mode",
            "cwd",
            "env",
            "target",
            "remote_profile_id",
            "remote_cwd",
            "solo_mode",
            "cursor_transport",
            "cursor_data_dir",
            "cursor_cli_version",
        )
    }
    effective_env = provider_subprocess_env(AgentType(tab.agent_type).value, os.environ, tab.env)
    values["provider_environment"] = {
        key: value
        for key, value in effective_env.items()
        if (
            key.startswith(
                (
                    "ANTHROPIC_",
                    "CLAUDE_",
                    "CODEX_",
                    "OPENAI_",
                    "CURSOR_",
                    "TRAE_",
                    "MASO_",
                )
            )
            and not key.startswith("CLAUDE_HUB_")
        )
        or key
        in {
            "HOME",
            "XDG_CONFIG_HOME",
            "MODEL",
            "API_KEY",
            "API_BASE_URL",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "no_proxy",
        }
    }
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def _cursor_database_exists(transport: Any) -> bool:
    """Cursor's constructive --resume / ACP session load needs an authoritative existing DB."""
    from ._cursor_verify import (
        _cwd_hash,
        _expand_with_home,
        _read_agent_id_from_db,
        resolve_cursor_roots,
    )

    env = transport._build_env()
    raw_home = env.get("HOME")
    effective_home = Path(raw_home).expanduser() if raw_home else Path.home()
    root, acp_root = resolve_cursor_roots(env=env, cwd=transport._cwd)
    data_dir = env.get("CURSOR_DATA_DIR")
    if data_dir and data_dir.strip():
        resolved_data = _expand_with_home(data_dir, effective_home, transport._cwd)
        if resolved_data.resolve() != root.resolve():
            return False
    cid = transport._conversation_id
    if (
        isinstance(cid, str)
        and cid
        and "/" not in cid
        and "\\" not in cid
        and cid not in {".", ".."}
    ):
        acp_sessions = acp_root / "acp-sessions"
        acp_session_dir = acp_sessions / cid
        acp_db = acp_session_dir / "store.db"
        try:
            if (
                not acp_sessions.is_symlink()
                and not acp_session_dir.is_symlink()
                and not acp_db.is_symlink()
                and acp_db.is_file()
                and acp_db.resolve().parent.parent == acp_sessions.resolve()
                and _read_agent_id_from_db(acp_db) == cid
            ):
                return True
        except OSError:
            pass
    bucket = root / "chats" / _cwd_hash(transport._cwd)
    matches = 0
    try:
        if bucket.is_symlink():
            return False
        for index, chat in enumerate(bucket.iterdir()):
            if index >= 1000:
                return False
            db = chat / "store.db"
            if chat.is_symlink() or db.is_symlink() or not db.is_file():
                continue
            if db.resolve().parent.parent != bucket.resolve():
                continue
            if _read_agent_id_from_db(db) == transport._conversation_id:
                matches += 1
        return matches == 1
    except OSError:
        return False


def _goal_control_digest(goal: GoalRun, tab: Any, continuation_id: str | None = None) -> str:
    # Shutdown/recovery may change status and accounting. Human mutations use
    # durable idempotency entries; only this recovery's own resume is exempt.
    mutations = dict(goal.idempotency)
    if continuation_id is not None and mutations.get(continuation_id) == "resume":
        mutations.pop(continuation_id)
    identity = {
        "goal_id": goal.id,
        "goal_created_at": goal.created_at,
        "tab_created_at": tab.created_at,
        "mutations": mutations,
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()


def _worker_session(session_id: str) -> tuple[Any, str]:
    from . import managed_chat, workspace_manager
    from .session_seat import SessionSeatMismatch

    session = workspace_manager.sessions.get(session_id)
    task = (
        workspace_manager.tasks.get(session.current_task_id or session.task_id or "")
        if session
        else None
    )
    if (
        session is None
        or task is None
        or task.session_id != session.id
        or task.workspace_id != session.workspace_id
        or task.execution_control != "workspace"
        or task.status != "working"
        or task.execution_released
        or task.human_acceptance_requested_at
        or (task.liveness and task.liveness.escalated_at)
        or session.session_kind != SessionKind.CHAT
        or session.chat_mode == "plan"
        or session.status in {"stopped", "needs_input", "error", "done"}
        or managed_chat.question_input_blocked(session, "restart")
        or session.archived
        or session.chat_paused
        or session.uncertain_call_ids
        or session.pending_call_ids
        or not session.agent_session_id_verified
        or not session.agent_session_id
    ):
        raise ContinuationSkipped("The active worker assignment could not be verified")
    try:
        workspace_manager._assert_session_seat(session)
    except SessionSeatMismatch as exc:
        raise ContinuationSkipped("The original managed Chat seat is no longer registered") from exc
    identity = [
        task.workspace_id,
        task.id,
        task.execution_epoch,
        task.review_cycle,
        session.id,
        session.tab_id,
        session.created_at.isoformat(),
        session.workspace_path,
    ]
    return session, hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _origins(goal: bool, managed: bool) -> set[str]:
    if managed:
        return {"workspace", "workspace_restart"}
    return {"goal"} if goal else {"web", "restart_continuation"}


def _eligible_tab(tab_id: str, *, goal_id: str | None = None) -> Any:
    from . import ttyd_manager, workspace_manager
    from .goal_run import get_goal_manager

    tab = ttyd_manager.get_tab(tab_id)
    if (
        tab is None
        or getattr(tab, "archived", False)
        or tab.session_kind != SessionKind.CHAT
        or getattr(tab, "workspace_id", None)
        or getattr(tab, "workspace_role", None)
        or str(getattr(tab, "chat_mode", "default")) in {"plan", "ChatMode.PLAN"}
        or not getattr(tab, "agent_session_id_verified", False)
        or not tab.agent_session_id
    ):
        raise ContinuationSkipped("Chat is no longer eligible for automatic continuation")
    if any(session.tab_id == tab_id for session in workspace_manager.sessions.values()):
        raise ContinuationSkipped("Managed work retains its own recovery owner")
    goal = get_goal_manager().current(tab_id)
    if (
        goal is not None
        and goal.execution_owner == "provider_native"
        and goal.status not in TERMINAL_GOAL_STATUSES
    ):
        raise ContinuationSkipped("Provider-native Goal retains its own recovery controls")
    if goal_id is not None:
        if goal is None or goal.id != goal_id:
            raise ContinuationSkipped("The original Goal is no longer current")
    elif goal is not None and (
        goal.status not in TERMINAL_GOAL_STATUSES or goal.dispatch_state.value != "idle"
    ):
        raise ContinuationSkipped("The Goal retains its own recovery controls")
    if any(
        run.tab_id == tab_id and workspace_manager._chat_run_active(run)
        for run in workspace_manager.scheduled_task_runs.values()
    ):
        raise ContinuationSkipped("Scheduled work retains its own recovery owner")
    return tab


async def capture_interrupted_chats() -> None:
    """Called after send admission closes, before tailers terminalize turns."""
    from ..api import agent_stream as api
    from .goal_run import get_goal_manager

    state = restart.get_store().read()
    operation = state.get("operation") or {}
    launcher_id = os.environ.get("CLAUDE_HUB_LAUNCHER_ID")
    if (
        not _operation_matches(operation, capturing=True)
        or not launcher_id
        or state.get("launcher_id") != launcher_id
        or "chat_recovery" in operation
    ):
        return
    from . import workspace_manager

    reviews = workspace_manager.interrupted_blind_reviews()
    # Persist before cancelling the reviewer coroutine. It can no longer
    # translate transport shutdown into a review verdict after this point.
    with restart.get_store().locked() as current:
        live = current.get("operation") or {}
        if (
            live.get("id") != operation["id"]
            or not _operation_matches(live, capturing=True)
            or "chat_recovery" in live
        ):
            return
        live["chat_recovery"] = ChatRecovery(
            launcher_id=launcher_id, captured_at=time.time(), targets=[], reviews=reviews
        ).model_dump()
    workspace_manager.park_blind_reviews(reviews)
    tailers = [
        (tailer, managed)
        for manager, managed in ((api._tab_tailer_manager, False), (api._tailer_manager, True))
        if manager is not None
        for tailer in manager.tailers()
    ]
    for tailer, managed in tailers:
        # Admission is already closed. A send that still owns this lock
        # has uncertain delivery and cannot safely justify a continuation.
        if tailer._send_lock.locked():
            continue
        async with tailer._send_lock:
            transport = tailer.native_transport
            turn_id = tailer._active_turn_id
            if (
                transport is None
                or not transport.turn_in_flight
                or not turn_id
                or tailer.hard_failed
                or tailer.native_error
                or transport.last_error
                or tailer._turn_teardown_pending
                or tailer._turn_completed_seen
                or tailer._pending_approvals
                or tailer._blocking_approval_call_ids
                or tailer._waiting_for_model_capacity
                or getattr(transport, "_delivery_uncertain", False)
            ):
                continue
            try:
                goal = get_goal_manager().current(transport.session.tab_id)
                goal_deferred = False
                if goal is not None and goal.status == GoalRunStatus.ACTIVE:
                    goal_deferred = (
                        goal.dispatch_state == GoalDispatchState.IDLE
                        and goal.resume_after_turn
                        and not tailer._goal_protocol_turn
                    )
                    if not goal_deferred and not (
                        goal.dispatch_state == GoalDispatchState.DISPATCHED
                        and goal.current_turn_id == turn_id
                        and goal.pending_step_id == turn_id
                        and tailer._goal_protocol_turn
                    ):
                        continue
                else:
                    goal = None
                    if tailer._goal_protocol_turn:
                        continue
                assignment = None
                if managed:
                    tab, assignment = _worker_session(transport.session.id)
                    if goal is not None or tab.created_at != transport.session.created_at:
                        continue
                else:
                    tab = _eligible_tab(transport.session.tab_id, goal_id=goal.id if goal else None)
                if transport._conversation_id != tab.agent_session_id:
                    continue
                goal_digest = _goal_control_digest(goal, tab) if goal else None
                turn = await tailer.store.find_turn_start(turn_id)
                origins = _origins(goal is not None and not goal_deferred, managed)
                if turn is None:
                    continue
                metadata = turn.payload.get("metadata", {})
                if not isinstance(metadata, dict) or metadata.get("origin", "web") not in origins:
                    continue
                target = ChatContinuation(
                    tab_id=transport.session.tab_id,
                    managed_session_id=tab.id if managed else None,
                    assignment_digest=assignment,
                    turn_id=turn_id,
                    start_sequence=turn.stream_sequence,
                    conversation_id=tab.agent_session_id,
                    config_digest=_config_digest(tab),
                    goal_id=goal.id if goal else None,
                    goal_control_digest=goal_digest,
                    goal_deferred=goal_deferred,
                    continuation_id=str(
                        uuid5(
                            NAMESPACE_URL,
                            f"claude-hub:restart:{operation['id']}:{tab.id}:{turn_id}",
                        )
                    ),
                )
                # Commit each verified target before inspecting the next stream.
                # A slow store or a later capture timeout cannot discard earlier rows.
                with restart.get_store().locked() as current:
                    live = current.get("operation") or {}
                    if live.get("id") != operation["id"] or not _operation_matches(
                        live, capturing=True
                    ):
                        return
                    rows = live["chat_recovery"]["targets"]
                    if (
                        target.tab_id not in live.get("chat_recovery_vetoes", [])
                        and len(rows) < 1000
                    ):
                        rows.append(target.model_dump())
            except ContinuationSkipped:
                continue
            except Exception:
                logger.exception("Could not capture interrupted turn %s", turn_id)


def _change_target(
    operation_id: str, target: ChatContinuation, state: str, reason: str = ""
) -> bool:
    with restart.get_store().locked() as current:
        operation = current.get("operation") or {}
        if _recovery(operation) is None or operation.get("id") != operation_id:
            return False
        for row in operation.get("chat_recovery", {}).get("targets", []):
            if row.get("continuation_id") == target.continuation_id:
                expected = "pending" if state == "claimed" else "claimed"
                if row.get("state") != expected:
                    return False
                row.update(state=state, reason=reason)
                if state == "claimed":
                    row["claimed_by_instance_id"] = restart.INSTANCE_ID
                return True
    return False


def _assert_claim(operation_id: str, target: ChatContinuation) -> None:
    state = restart.get_store().read()
    operation = state.get("operation") or {}
    recovery = _recovery(operation)
    if recovery is None or not 0 <= time.time() - recovery.captured_at <= MAX_RECOVERY_AGE_SECONDS:
        raise ContinuationSkipped(
            "Automatic continuation expired; check the Chat before continuing"
        )
    if (
        recovery.launcher_id == os.environ.get("CLAUDE_HUB_LAUNCHER_ID")
        and state.get("launcher_id") == recovery.launcher_id
        and operation.get("id") == operation_id
        and target.tab_id not in operation.get("chat_recovery_vetoes", [])
        and _operation_matches(operation, capturing=False)
    ):
        for row in operation.get("chat_recovery", {}).get("targets", []):
            if (
                row.get("continuation_id") == target.continuation_id
                and row.get("state") == "claimed"
                and row.get("claimed_by_instance_id") == restart.INSTANCE_ID
            ):
                return
    raise ContinuationSkipped("Automatic continuation was cancelled or superseded")


async def _verify_interruption(store: Any, target: ChatContinuation) -> None:
    from .agent_stream.store import TurnLifecycleState
    from .agent_stream.tailer import _RUNTIME_INTERRUPTED_MESSAGE

    snapshot = await store.inspect_turn_lifecycle(target.continuation_id)
    if snapshot.state != TurnLifecycleState.NOT_STARTED or snapshot.latest_unfinished is not None:
        raise ContinuationSkipped("A turn has already started; automatic replay is disabled")
    sequence = target.start_sequence - 1
    latest_start = None
    interrupted = False
    cancelled = False
    while True:
        page = await store.read_since(sequence, 500, compact=False)
        for event in page.events:
            if event.type == "turn_started":
                latest_start = event
            if event.turn_id == target.turn_id:
                if event.type == "error" and (
                    event.payload.get("runtime_interrupted") is True
                    or event.payload.get("message") == _RUNTIME_INTERRUPTED_MESSAGE
                ):
                    interrupted = True
                if event.type == "turn_completed":
                    cancelled = event.payload.get("status") == "cancelled"
        if not page.has_more:
            break
        sequence = page.next_sequence
    if (
        latest_start is None
        or latest_start.turn_id != target.turn_id
        or latest_start.stream_sequence != target.start_sequence
        or not interrupted
        or not cancelled
    ):
        raise ContinuationSkipped("The original turn was completed, stopped, or superseded")
    metadata = latest_start.payload.get("metadata", {})
    origins = _origins(
        target.goal_id is not None and not target.goal_deferred,
        target.managed_session_id is not None,
    )
    if not isinstance(metadata, dict) or metadata.get("origin", "web") not in origins:
        raise ContinuationSkipped("The interrupted turn belongs to a different recovery owner")


def _validate_goal(target: ChatContinuation, tab: Any) -> GoalRun:
    from .goal_run import get_goal_manager

    goal = get_goal_manager().current(target.tab_id)
    if (
        goal is None
        or goal.execution_owner == "provider_native"
        or goal.id != target.goal_id
        or _goal_control_digest(goal, tab, target.continuation_id) != target.goal_control_digest
    ):
        raise ContinuationSkipped("The Goal or its user controls changed")
    resumed = goal.idempotency.get(target.continuation_id) == "resume"
    if not resumed:
        if goal.status != GoalRunStatus.PAUSED:
            raise ContinuationSkipped("The interrupted Goal is no longer paused")
    elif goal.status != GoalRunStatus.ACTIVE:
        raise ContinuationSkipped("The resumed Goal was stopped or completed")
    elif target.goal_deferred:
        if not goal.resume_after_turn or goal.dispatch_state != GoalDispatchState.IDLE:
            raise ContinuationSkipped("The deferred Goal already advanced")
    elif goal.current_turn_id != target.continuation_id:
        raise ContinuationSkipped("A different Goal step is current")
    return goal


async def _park_failed_deferred_goal(target: ChatContinuation) -> None:
    """Park only our own deferral while the caller holds Goal admission."""
    if not target.goal_id or not target.goal_deferred:
        return
    from . import ttyd_manager
    from .goal_run import get_goal_manager

    tab = ttyd_manager.get_tab(target.tab_id)
    if tab is None:
        return
    try:
        goal = _validate_goal(target, tab)
    except ContinuationSkipped:
        return
    if goal.resume_after_turn and goal.idempotency.get(target.continuation_id) == "resume":
        await get_goal_manager().pause(goal.id, target.continuation_id + ":failed")


async def _continue_chat(operation_id: str, target: ChatContinuation) -> None:
    from ..api import agent_stream as api
    from .agent_stream.store import AgentStreamStore
    from .goal_run import get_goal_admission_lock, get_goal_manager

    transport = None
    handed_off = False
    try:
        async with get_goal_admission_lock(target.tab_id):
            try:

                def validate_identity() -> None:
                    _assert_claim(operation_id, target)
                    if api._native_input_shutting_down:
                        raise ContinuationSkipped("The service is shutting down")
                    if transport is not None and (
                        manager.get_tailer(session.id) is not tailer
                        or tailer.native_transport is not transport
                    ):
                        raise ContinuationSkipped("The Chat runtime was replaced")
                    if target.managed_session_id:
                        tab, assignment = _worker_session(target.managed_session_id)
                        if assignment != target.assignment_digest or tab.tab_id != target.tab_id:
                            raise ContinuationSkipped("Worker assignment changed")
                    else:
                        tab = _eligible_tab(target.tab_id, goal_id=target.goal_id)
                    if target.goal_id is not None:
                        _validate_goal(target, tab)
                    if (
                        tab.agent_session_id != target.conversation_id
                        or _config_digest(tab) != target.config_digest
                    ):
                        raise ContinuationSkipped("Chat configuration or conversation changed")

                async def validate() -> None:
                    validate_identity()
                    await _verify_interruption(store, target)
                    if transport is not None and session.agent_type == AgentType.CURSOR:
                        if not await asyncio.to_thread(_cursor_database_exists, transport):
                            raise ContinuationSkipped(
                                "The original Cursor conversation store could not be verified"
                            )
                    _assert_claim(operation_id, target)

                if target.managed_session_id:
                    session, _ = _worker_session(target.managed_session_id)
                    manager = api._get_tailer_manager()
                else:
                    session = api._terminal_tab_session_or_404(target.tab_id)
                    manager = api._get_tab_tailer_manager()
                store = AgentStreamStore(session.workspace_id, session.id)
                await validate()
                tailer = await manager.ensure_started(
                    session, required_conversation_id=target.conversation_id
                )
                transport = tailer.native_transport
                if transport is None:
                    raise ContinuationSkipped("Native provider is unavailable")
                transport.require_resumed_conversation(
                    target.conversation_id, before_delivery=validate_identity
                )
                await transport.start()
                transport.check_resumed_conversation()
                await validate()
                metadata = {
                    "origin": (
                        "workspace_restart" if target.managed_session_id else "restart_continuation"
                    ),
                    "restart_id": operation_id,
                    "interrupted_turn_id": target.turn_id,
                }
                if target.goal_id is not None and not target.goal_deferred:
                    dispatch_failure: Exception | None = None

                    async def dispatch_goal(goal: GoalRun, prompt: str) -> str:
                        nonlocal handed_off, dispatch_failure
                        if (
                            goal.id != target.goal_id
                            or goal.pending_step_id != target.continuation_id
                        ):
                            raise ContinuationSkipped("The restart Goal step was superseded")
                        try:
                            await manager.send_message(
                                session,
                                prompt,
                                [],
                                target.continuation_id,
                                visible_text="Continue active Goal",
                                before_send=validate,
                                before_delivery=validate_identity,
                                turn_metadata={
                                    **metadata,
                                    "origin": "goal",
                                    "protocol": "goal-continuation-v1",
                                },
                            )
                        except Exception as exc:
                            dispatch_failure = exc
                            raise
                        handed_off = True
                        # A fast completion may dispatch the next normal Goal step
                        # before resume() returns. Its input must not inherit this guard.
                        transport.require_resumed_conversation(None)
                        return target.continuation_id

                    await get_goal_manager().resume(
                        target.goal_id,
                        target.continuation_id,
                        step_id=target.continuation_id,
                        dispatch=dispatch_goal,
                    )
                    if not handed_off:
                        if dispatch_failure is not None:
                            raise dispatch_failure
                        raise ContinuationSkipped("The Goal continuation was not dispatched")
                else:
                    if target.goal_id is not None:
                        await get_goal_manager().resume(
                            target.goal_id, target.continuation_id, after_current_turn=True
                        )
                    await manager.send_message(
                        session,
                        CONTINUATION_TEXT,
                        [],
                        target.continuation_id,
                        before_send=validate,
                        before_delivery=validate_identity,
                        turn_metadata=metadata,
                        allow_question_answer=False,
                    )
                    handed_off = True
                    transport.require_resumed_conversation(None)
            finally:
                if transport is not None:
                    transport.require_resumed_conversation(None)
                if not handed_off and target.goal_deferred:
                    # Finish our deferral before a queued objective edit changes
                    # the control digest without intentionally resuming the Goal.
                    cleanup = asyncio.create_task(_park_failed_deferred_goal(target))
                    cancelled = False
                    while not cleanup.done():
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            cancelled = True
                    cleanup.result()
                    if cancelled:
                        raise asyncio.CancelledError

        _change_target(operation_id, target, "started")
    except ContinuationSkipped as exc:
        _change_target(operation_id, target, "skipped", str(exc))
    except asyncio.CancelledError:
        # A claimed attempt may have reached the provider. Never replay it.
        _change_target(
            operation_id,
            target,
            "failed",
            "Continuation interrupted; check the Chat before continuing",
        )
        raise
    except Exception:
        logger.exception("Automatic restart continuation needs attention for tab %s", target.tab_id)
        _change_target(
            operation_id,
            target,
            "failed",
            "Automatic continuation failed; check the Chat before continuing",
        )


async def continue_interrupted_chats(*, reviewers_ready: bool = True) -> None:
    """Consume only this launcher's valid planned-restart intent, at most once."""
    state = restart.get_store().read()
    operation = state.get("operation") or {}
    if not _operation_matches(operation, capturing=False):
        return
    recovery = _recovery(operation)
    if recovery is None:
        return
    if (
        recovery.launcher_id != os.environ.get("CLAUDE_HUB_LAUNCHER_ID")
        or state.get("launcher_id") != recovery.launcher_id
    ):
        return
    for target in recovery.targets:
        if target.state == "claimed" and target.claimed_by_instance_id != restart.INSTANCE_ID:
            _change_target(
                operation["id"],
                target,
                "failed",
                "A prior continuation attempt may have been sent; check the Chat before continuing",
            )
    if not 0 <= time.time() - recovery.captured_at <= MAX_RECOVERY_AGE_SECONDS:
        for target in recovery.targets:
            if target.state == "pending" and _change_target(operation["id"], target, "claimed"):
                _change_target(
                    operation["id"],
                    target,
                    "failed",
                    "Automatic continuation expired; check the Chat before continuing",
                )
        return
    if recovery.reviews and reviewers_ready:
        from . import workspace_manager

        with restart.get_store().locked() as current:
            live = current.get("operation") or {}
            if live.get("id") != operation["id"] or not _operation_matches(live, capturing=False):
                return
            # Consume before dispatch. A crash after this write cannot replay a review.
            pending = live["chat_recovery"].pop("reviews", [])
        for ticket in recovery.reviews:
            if ticket.model_dump() in pending:
                try:
                    workspace_manager.resume_blind_review(ticket, operation["id"])
                except Exception:
                    logger.exception("Failed to resume blind review for task %s", ticket.task_id)

    semaphore = asyncio.Semaphore(4)

    async def attempt(target: ChatContinuation) -> None:
        try:
            async with semaphore:
                if _change_target(operation["id"], target, "claimed"):
                    async with asyncio.timeout(60 if target.managed_session_id else None):
                        await _continue_chat(operation["id"], target)
        except TimeoutError:
            logger.warning("Timed out resuming worker %s", target.managed_session_id)
        finally:
            if target.managed_session_id:
                _recovering_workers.discard(target.managed_session_id)

    targets = [target for target in recovery.targets if target.state == "pending"]
    workers = {t.managed_session_id for t in targets if t.managed_session_id} - _recovering_workers
    _recovering_workers.update(workers)
    try:
        await asyncio.gather(
            *(
                attempt(t)
                for t in targets
                if not t.managed_session_id or t.managed_session_id in workers
            )
        )
    finally:
        _recovering_workers.difference_update(workers)


async def stop_worker_continuation(
    session: Any, expected_turn_id: str | None
) -> tuple[str | None, bool]:
    """Map Stop to the replacement turn and recognize a revoked, still-idle wake."""
    from .agent_stream.store import AgentStreamStore

    state = restart.get_store().read()
    operation = state.get("operation")
    if _operation_matches(operation, capturing=True):
        return cancel_pending_continuation(session.tab_id, expected_turn_id), False
    if not _operation_matches(operation, capturing=False):
        return None, False
    recovery = _recovery(operation)
    if (
        recovery is None
        or recovery.launcher_id != state.get("launcher_id")
        or recovery.launcher_id != os.environ.get("CLAUDE_HUB_LAUNCHER_ID")
        or not 0 <= time.time() - recovery.captured_at <= MAX_RECOVERY_AGE_SECONDS
    ):
        return None, False
    for row in recovery.targets:
        if row.managed_session_id != session.id or row.tab_id != session.tab_id:
            continue
        if expected_turn_id not in {None, row.turn_id, row.continuation_id}:
            continue
        try:
            _, assignment = _worker_session(session.id)
            if row.assignment_digest != assignment:
                return None, False
        except ContinuationSkipped:
            return None, False
        translated = cancel_pending_continuation(session.tab_id, expected_turn_id)
        if row.state in {"pending", "claimed"}:
            try:
                await _verify_interruption(AgentStreamStore(session.workspace_id, session.id), row)
            except ContinuationSkipped:
                pass  # A newer turn wins. Ordinary runtime Stop decides what to pause.
            else:
                return translated, True
        return translated, False
    return None, False


def cancel_pending_continuation(
    tab_id: str,
    expected_turn_id: str | None,
    *,
    goal_id: str | None = None,
    veto_capture: bool = False,
) -> str | None:
    """Revoke recovery without letting stale controls target a different Goal."""
    with restart.get_store().locked() as current:
        operation = current.get("operation") or {}
        recovering = _operation_matches(operation, capturing=False)
        if not (recovering or _operation_matches(operation, capturing=True)):
            return None
        if veto_capture:
            # Capture builds candidates across awaits. Archive must also veto
            # candidates not yet published, even after a subsequent unarchive.
            vetoes = operation.setdefault("chat_recovery_vetoes", [])
            if tab_id not in vetoes:
                vetoes.append(tab_id)
        if _recovery(operation) is None:
            return None
        for row in operation.get("chat_recovery", {}).get("targets", []):
            if goal_id is not None and row.get("goal_id") != goal_id:
                continue
            if row.get("tab_id") == tab_id and expected_turn_id is None:
                if row.get("state") in {"pending", "claimed"}:
                    row.update(state="skipped", reason="Stopped by the user")
                # Generic Stop must still stop the current turn, including a
                # newer manual turn after an earlier continuation completed.
                return None
            if (
                row.get("tab_id") == tab_id
                and row.get("state") in {"pending", "claimed", "started"}
                and expected_turn_id in {None, row.get("turn_id"), row.get("continuation_id")}
            ):
                row.update(state="skipped", reason="Stopped by the user")
                # Before shutdown the original turn still owns the transport;
                # only the replacement instance may translate Stop to its new id.
                return str(row["continuation_id"]) if recovering else None
    return None
