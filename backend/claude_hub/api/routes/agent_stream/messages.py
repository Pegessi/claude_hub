"""Authenticated receipt API and native transport adapter for ordinary tab inboxes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException

from ....auth.dependencies import get_current_user
from ....models import AgentStreamEvent, AgentStreamEventType, SessionKind, User
from ....models.chat_message import (
    ChatMessageCreate,
    ChatMessageEnvelope,
    ChatMessageReceipt,
)
from ....services.chat_delivery_evidence import inspect_tab_turn_activity
from ....services.chat_message_inbox import (
    GOAL_OWNERSHIP_WAITING_REASON,
    ChatMessageInbox,
    InboxError,
    InboxEvidence,
    InboxTarget,
    inspect_chat_delivery,
)
from ....services.runtime_isolation import resolve_runtime_home

logger = logging.getLogger("claude_hub.api.agent_stream.messages")

_inbox: ChatMessageInbox | None = None


def _target(tab_id: str) -> InboxTarget:
    from ....services import ttyd_manager
    from ... import agent_stream as stream
    from .dispatch import require_tab_input_available

    try:
        session = stream._terminal_tab_session_or_404(tab_id)
        if session.session_kind != SessionKind.CHAT or not stream._is_chat_native(session):
            raise InboxError(409, "Target must be an ordinary native Chat tab")
        tab = ttyd_manager.get_tab(tab_id)
        assert tab is not None
        if tab.archived:
            waiting = "archived"
        else:
            require_tab_input_available(tab_id)
            waiting = None
    except HTTPException as exc:
        raise InboxError(exc.status_code, str(exc.detail)) from exc
    # Hash execution configuration, including secrets without exposing values.
    # Name/archive state/provider-assigned initial conversation ID are excluded.
    identity = {
        "created_at": tab.created_at.isoformat(),
        "agent_type": tab.agent_type.value,
        "session_kind": tab.session_kind.value,
        "target": tab.target.value,
        "cwd": tab.cwd,
        "env": tab.env,
        "chat_mode": tab.chat_mode.value,
        "cursor_transport": tab.cursor_transport,
    }
    incarnation = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return InboxTarget(
        incarnation,
        tab.agent_session_id if tab.agent_session_id_verified else None,
        waiting,
    )


def _require_actor(item: ChatMessageEnvelope) -> None:
    from ....config import settings

    # Preserve local-network shared trust. This is not per-agent identity.
    if (
        item.kind in {"subagent_result", "subagent_advisory"}
        or item.scheduled_run_id
        or item.principal == "local"
        or not settings.auth_enabled
    ):
        return
    allowed_ids = settings.allowed_open_ids_list
    allowed_emails = [email.lower() for email in settings.allowed_emails_list]
    if allowed_ids and item.principal not in allowed_ids:
        raise InboxError(403, "Chat message sender authorization was revoked")
    if (
        not allowed_ids
        and allowed_emails
        and (item.principal_email or "").lower() not in allowed_emails
    ):
        raise InboxError(403, "Chat message sender authorization was revoked")


async def ensure_chat_runtime(tab_id: str) -> bool:
    """Ensure a direct Chat tab's native runtime is spawned and ready.

    Shared inbox cold-runtime gate. Idempotent: a warm Chat returns
    immediately; a cold or idle-reaped Chat is lazily created and its consumer
    started. Returns ``True`` only once a turn can actually be delivered, so the
    scheduler parks and retries while a first-time provider spawn (or a Codex
    app-server handshake) is still in flight instead of delivering into a
    runtime that does not exist yet.
    """
    from ....services.agent_stream.tailer import StructuredSourceUnavailable
    from ... import agent_stream as stream

    session = stream._terminal_tab_stream_session(tab_id)
    if session is None:
        return False
    manager = stream._get_tab_tailer_manager()
    try:
        tailer = await manager.ensure_started(session)
    except (ValueError, StructuredSourceUnavailable):
        stream.logger.info(
            "scheduled Chat cold runtime unavailable for tab=%s; will retry",
            tab_id,
        )
        return False
    transport = tailer.native_transport
    if transport is None or tailer.native_error is not None or manager.hard_failed(session.id):
        return False
    # Let the freshly started consumer's first tick run provider start().
    # Persistent app-servers also require a completed protocol handshake.
    if not tailer.native_started:
        await asyncio.sleep(0)
    if not tailer.native_ready:
        return False
    # Reconcile recoverable MASO adoption/uncertain-delivery state before gating
    # so a post-disconnect idle session (or post-root-completion subagent tree)
    # can clear _delivery_uncertain and _stream_failed_generation on inbox wake.
    if getattr(transport, "_adoption_journal", None) is not None:
        finish_fn = getattr(transport, "_finish_conversation_adoption", None)
        if callable(finish_fn):
            try:
                finish_fn()
            except Exception:
                pass
    if getattr(transport, "_delivery_uncertain", False) and not getattr(
        transport, "turn_in_flight", False
    ):
        reconcile_fn = getattr(transport, "_reconcile_uncertain_delivery", None)
        if callable(reconcile_fn):
            try:
                send_lock = getattr(transport, "_send_lock", None)
                if isinstance(send_lock, asyncio.Lock):
                    async with send_lock:
                        await reconcile_fn()
                else:
                    await reconcile_fn()
            except Exception:
                pass
    # Do not dispatch queued/scheduled turns into a quarantined or failed-stream
    # transport; parking in waiting avoids 0ms delivery_rejected tombstone storms.
    caps_fn = getattr(transport, "capabilities", None)
    if callable(caps_fn):
        try:
            caps = caps_fn()
            if getattr(caps, "recovery_required", False):
                return False
        except Exception:
            pass
    failed_gen = getattr(transport, "_stream_failed_generation", None)
    stdout_gen = getattr(transport, "_stdout_generation", None)
    if isinstance(failed_gen, int) and isinstance(stdout_gen, int) and failed_gen == stdout_gen:
        return False
    return True


async def _blocked_subagent_delivery(
    item: ChatMessageEnvelope,
) -> InboxError | None:
    """Cheap pre-flight for a background result, before any expensive gate.

    A busy parent is only acceptable when the active turn can absorb the result
    losslessly; everything else parks the intent for the turn-end handoff. An
    open question card on an otherwise idle Chat takes the same handoff: a new
    turn would bump the run epoch and orphan the card the user still has to
    answer.
    """
    from ... import agent_stream as stream

    session = stream._terminal_tab_stream_session(item.tab_id)
    if session is None:
        return None
    manager = stream._get_tab_tailer_manager()
    if await manager.turn_in_flight(session):
        steer_probe = getattr(manager, "can_steer_active_turn_in_place", None)
        if callable(steer_probe) and steer_probe(session):
            return None
        return InboxError(409, "Waiting for the current Chat turn")
    get_tailer = getattr(manager, "get_tailer", None)
    tailer = get_tailer(session.id) if callable(get_tailer) else None
    probe = getattr(tailer, "has_pending_question", None)
    if tailer is not None and callable(probe) and probe():
        return InboxError(409, "Waiting for the question answer")
    return None


def _bind_turn_guard_listener(item: ChatMessageEnvelope, session: object) -> None:
    """Let the runtime wake the inbox the instant its turn guard is released.

    Without this the inbox can only learn about a released guard from the
    periodic coordinator pass, which is what made a finished child result feel
    late even after the parent turn had ended.
    """
    from ... import agent_stream as stream

    manager = stream._get_tab_tailer_manager()
    get_tailer = getattr(manager, "get_tailer", None)
    tailer = get_tailer(getattr(session, "id", "")) if callable(get_tailer) else None
    transport = getattr(tailer, "native_transport", None)
    if transport is None:
        return
    inbox = _inbox
    if inbox is None:
        return

    tab_id = item.tab_id

    def _notify() -> None:
        inbox.note_runtime_ready(tab_id)

    transport._turn_guard_release_listener = _notify


_TERMINAL_GOAL_STATUSES = {"complete", "cancelled", "failed"}


def _tailer_for(session: object) -> object | None:
    from ... import agent_stream as stream

    manager = stream._get_tab_tailer_manager()
    get_tailer = getattr(manager, "get_tailer", None)
    return get_tailer(getattr(session, "id", "")) if callable(get_tailer) else None


def _in_place_injection_available(tailer: object | None) -> bool:
    probe = getattr(tailer, "can_inject_active_turn_in_place", None)
    return bool(probe()) if callable(probe) else False


def _goal_turn_allows_injection(goal: object, session: object) -> bool:
    """Whether this live turn is a Hub Goal continuation a result may join.

    A Goal owns its continuation turn down to the provider prompt: its text
    carries the Goal protocol and its completion drives the next step. A
    background result may only join that exact turn, and only while the Goal is
    running normally. Strict review, plan-only, signal-recovery and blocked
    turns keep the turn-end handoff so their protocol stays untouched.

    The live turn's identity comes from the tailer's protocol-quarantine flag,
    not from the turn metadata: a result injected earlier replaces that
    metadata, and a resumed continuation may carry no protocol marker at all.
    """
    if getattr(goal, "execution_owner", "hub_managed") != "hub_managed":
        return False
    status = getattr(goal, "status", None)
    if getattr(status, "value", None) != "active":
        return False
    if bool(getattr(goal, "strict_review_in_progress", False)):
        return False
    dispatch_state = getattr(goal, "dispatch_state", None)
    if getattr(dispatch_state, "value", None) != "dispatched":
        return False
    tailer = _tailer_for(session)
    if tailer is None or not bool(getattr(tailer, "_goal_protocol_turn", False)):
        return False
    metadata = getattr(tailer, "_active_turn_metadata", None) or {}
    if isinstance(metadata, dict):
        if metadata.get("skip_subagent_results"):
            return False
        if metadata.get("goal_turn_kind") in {"plan_only", "signal_recovery"}:
            # A steered plan/recovery turn carries no skip flag but must still
            # keep its read-only protocol untouched.
            return False
    active_turn_id = getattr(tailer, "_active_turn_id", None)
    if not isinstance(active_turn_id, str) or active_turn_id != getattr(
        goal, "current_turn_id", None
    ):
        return False
    return _in_place_injection_available(tailer)


def _native_goal_turn_allows_injection(goal: object, session: object) -> bool:
    """Whether a live provider-native Goal turn can absorb a result losslessly."""
    if getattr(goal, "execution_owner", None) != "provider_native":
        return False
    if getattr(getattr(goal, "status", None), "value", None) != "active":
        return False
    if bool(getattr(goal, "provider_stop_pending", False)):
        return False
    if bool(getattr(goal, "strict_review_in_progress", False)):
        return False
    return _in_place_injection_available(_tailer_for(session))


def _joins_live_goal_turn(goal: object, session: object) -> bool:
    return _goal_turn_allows_injection(goal, session) or _native_goal_turn_allows_injection(
        goal, session
    )


def _background_result_goal_block(
    goal: object, session: object, *, live_turn: bool
) -> InboxError | None:
    """Gate one background result by Goal state instead of blanket ownership.

    Returns the park reason, or ``None`` when the result may be delivered. The
    result is never a user steer: it either joins the Goal's live turn in place
    or runs as its own background turn once the Goal has no turn lane. States
    that must not be bypassed keep the turn-end handoff, and every one of them
    ends when the Goal's own turn starts or the user releases it.
    """
    status = getattr(getattr(goal, "status", None), "value", None)
    if status in _TERMINAL_GOAL_STATUSES:
        return None
    if getattr(goal, "execution_owner", "hub_managed") == "provider_native":
        # The Hub never dispatches a native Goal turn, so Hub ownership cannot
        # strand the result; only a turn it cannot join, or the provider's own
        # stop/decision, parks it.
        if bool(getattr(goal, "provider_stop_pending", False)):
            return InboxError(409, "Waiting for the provider Goal stop to complete")
        if status == "active":
            if _native_goal_turn_allows_injection(goal, session):
                return None
            if not live_turn:
                return None
            return InboxError(409, "Waiting for the current Chat turn")
        if status == "blocked":
            return InboxError(409, "Waiting for the provider Goal to release ownership")
        # Paused, usage-limited and budget-limited Goals release the tab, exactly
        # as they already do for ordinary Chat input.
        return None
    # Hub-managed Goal.
    if bool(getattr(goal, "strict_review_in_progress", False)):
        return InboxError(409, "Waiting for strict Goal review")
    dispatch_state = getattr(getattr(goal, "dispatch_state", None), "value", None)
    if status not in {"active", "blocked"}:
        # Paused, usage-limited and budget-limited Goals release the tab exactly
        # as they already do for ordinary Chat input. They own no live lane, so
        # the result may still join a live user turn or start its own turn.
        if dispatch_state != "idle":
            return InboxError(409, "Waiting for the Goal's continuation turn")
        return None
    if bool(getattr(goal, "resume_after_turn", False)):
        # A deferred resume dispatches the Goal's own continuation as soon as the
        # current turn ends. A standalone result turn would collide with that
        # dispatch and pause the Goal as uncertain.
        return InboxError(409, "Waiting for the Goal's continuation turn")
    from ....services.goal_run.policy import (
        goal_blocks_for_plan_approval,
        goal_blocks_for_review_decision,
        goal_review_decision_wait_reason,
    )

    if goal_blocks_for_plan_approval(goal):
        return InboxError(409, "Waiting for Goal plan approval")
    if _goal_turn_allows_injection(goal, session):
        return None
    if goal_blocks_for_review_decision(goal):
        return InboxError(409, goal_review_decision_wait_reason(goal))
    if dispatch_state != "idle":
        # The Goal's own continuation is pending or already live; the result
        # joins that turn instead of opening a competing lane.
        return InboxError(409, "Waiting for the Goal's continuation turn")
    if live_turn:
        return InboxError(409, "Waiting for the current Chat turn")
    # Neither a dispatch lane nor a live turn owns the tab. A Goal parked on
    # WAITING_SUBAGENTS will seamlessly resume via GoalRunController; other
    # non-review blocked states (worker / needs_input / signal_recovery) run as
    # an independent background turn without rewriting or answering the Goal.
    return None


async def _idle_root_boundary(manager: Any, session: Any) -> bool:
    """Whether the tab's open provider turn only waits on its native children.

    A tree-per-turn transport keeps its turn guard after the root reply ended.
    Reporting that boundary is an optimization, so a manager that cannot answer
    (or fails) keeps the conservative park it had before.
    """
    probe = getattr(manager, "idle_root_waiting_on_subagents", None)
    if not callable(probe):
        return False
    try:
        return bool(await probe(session))
    except Exception:
        logger.debug("Idle-root boundary probe failed", exc_info=True)
        return False


async def _active_turn_id(manager: Any, session: Any) -> tuple[bool, str | None]:
    """Probe the live active turn id when ``manager`` exposes it."""
    probe = getattr(manager, "active_turn_id", None)
    if not callable(probe):
        return False, None
    try:
        turn_id = await probe(session)
        return True, turn_id if isinstance(turn_id, str) and turn_id else None
    except Exception:
        logger.debug("Active turn probe failed; keeping Feishu lane held", exc_info=True)
        return True, None


async def _submit(item: ChatMessageEnvelope, before_delivery: Callable[[], None]) -> None:
    from ....services.agent_stream.runtime.values import NativeSteerUnavailable
    from ....services.goal_run import get_goal_admission_lock, get_goal_manager
    from ....services.goal_run.native import NativeGoalError
    from ....services.subagent_parent_notify import strip_subagent_prompt_bodies
    from ... import agent_stream as stream

    injectable = item.kind in {"subagent_result", "subagent_advisory"}
    async with get_goal_admission_lock(item.tab_id):
        _require_actor(item)
        if item.kind == "subagent_advisory":
            stale_reason = await _withdraw_stale_advisory_if_needed(item)
            if stale_reason is not None:
                return
        if injectable:
            blocked = await _blocked_subagent_delivery(item)
            if blocked is not None:
                raise blocked
        try:
            goal = await get_goal_manager().refresh_current(item.tab_id)
        except NativeGoalError as exc:
            raise InboxError(503, "Waiting for native Goal state confirmation") from exc
        session = None
        goal_join = False
        hub_goal_join = False
        resume_goal_for_subagent = False
        idle_root_next_turn = False
        manager = stream._get_tab_tailer_manager()
        if goal is not None and injectable:
            from ....services.goal_run.policy import goal_waits_for_subagents

            session = stream._terminal_tab_session_or_404(item.tab_id)
            live_turn = await manager.turn_in_flight(session)
            # A finished child result is gated by what the Goal is doing, not by
            # blanket ownership: it joins the Goal's live turn in place, resumes
            # a Goal parked on WAITING_SUBAGENTS, runs as its own background
            # turn when no Goal lane exists, and parks only for states it must
            # not bypass.
            blocked = _background_result_goal_block(goal, session, live_turn=live_turn)
            if blocked is not None:
                # Let the released turn guard wake this intent instead of
                # waiting out its probe backoff.
                _bind_turn_guard_listener(item, session)
                raise blocked
            hub_goal_join = _goal_turn_allows_injection(goal, session)
            goal_join = hub_goal_join or _native_goal_turn_allows_injection(goal, session)
            resume_goal_for_subagent = (
                item.kind == "subagent_result"
                and not goal_join
                and not live_turn
                and goal_waits_for_subagents(goal)
                and callable(getattr(get_goal_manager(), "resume_for_subagent", None))
            )
        elif goal is not None and (
            (goal.status.value in ({"active"} if item.scheduled_run_id else {"active", "blocked"}))
            or goal.dispatch_state.value != "idle"
        ):
            raise InboxError(409, GOAL_OWNERSHIP_WAITING_REASON)
        target = _target(item.tab_id)
        if target.waiting_reason:
            raise InboxError(409, target.waiting_reason)
        if session is None:
            session = stream._terminal_tab_session_or_404(item.tab_id)
        from ....services.agent_stream.question_answers import answers

        try:
            answers.guard_input(f"terminal-tab-{item.tab_id}", item.turn_id)
        except HTTPException as exc:
            raise InboxError(409, "Waiting for question answer reconciliation") from exc
        idle_root = await _idle_root_boundary(manager, session) if item.scheduled_run_id else False
        if item.scheduled_run_id:
            from ..feishu_bot.chat_gate import feishu_turn_holds_chat

            # A Feishu batch that is only waiting on its own native children no
            # longer needs the lane: its reply is already delivered, so a due
            # timer may share the tree through the next-turn boundary below.
            if idle_root:
                has_active_turn, active_turn_id = await _active_turn_id(manager, session)
                feishu_holds = (
                    feishu_turn_holds_chat(
                        item.tab_id,
                        idle_root_boundary=True,
                        active_turn_id=active_turn_id,
                    )
                    if has_active_turn
                    else feishu_turn_holds_chat(item.tab_id, idle_root_boundary=True)
                )
            else:
                feishu_holds = feishu_turn_holds_chat(item.tab_id, idle_root_boundary=False)
            if feishu_holds:
                raise InboxError(409, "Waiting for the current Chat turn")
        if not injectable and await manager.turn_in_flight(session):
            if item.scheduled_run_id and idle_root:
                # The provider turn already delivered its root reply and only
                # keeps its guard for native children. A due timer takes the
                # next-turn boundary; the transport never aborts them.
                idle_root_next_turn = True
            else:
                raise InboxError(409, "Waiting for the current Chat turn")
        if not await ensure_chat_runtime(item.tab_id):
            raise InboxError(503, "Waiting for the Chat runtime to start")
        if injectable:
            _bind_turn_guard_listener(item, session)
        if resume_goal_for_subagent and goal is not None:
            from ....models.goal_run import GoalDispatchState
            from ....services.goal_run.policy import GoalPolicyError

            async def check_goal_target() -> None:
                answers.guard_input(f"terminal-tab-{item.tab_id}", item.turn_id)
                inbox = get_inbox()
                _require_actor(item)
                current = inbox._target(item.tab_id)
                if current.incarnation != item.incarnation or current.waiting_reason:
                    raise InboxError(409, "Chat target changed before submission")

            try:
                resumed = await get_goal_manager().resume_for_subagent(
                    goal.id,
                    step_id=item.turn_id,
                    handoff_message_id=item.message_id,
                    handoff_label=item.label,
                    before_send=check_goal_target,
                    before_delivery=before_delivery,
                )
            except GoalPolicyError as exc:
                raise InboxError(409, str(exc)) from exc
            except HTTPException as exc:
                detail = str(exc.detail) if exc.detail else "Waiting for the Goal continuation"
                raise InboxError(exc.status_code, detail) from exc
            except NativeSteerUnavailable as exc:
                raise InboxError(
                    409,
                    "Waiting for the current Chat turn",
                    unaccepted=exc.authoritative_unaccepted,
                ) from exc
            except RuntimeError as exc:
                if "turn is already in flight" in str(exc):
                    raise InboxError(409, "Waiting for the current Chat turn") from exc
                raise
            inbox = _inbox
            if inbox is not None:
                live = inbox.messages.get(item.message_id)
                if live is not None and live.state not in {"completed", "cancelled", "failed"}:
                    if live.submission_started:
                        raise InboxError(
                            503,
                            resumed.status_message or "Goal continuation delivery uncertain",
                        )
                    if resumed.dispatch_state != GoalDispatchState.DISPATCHED:
                        raise InboxError(
                            409,
                            resumed.status_message or "Waiting for the Goal continuation to start",
                        )
                    if resumed.current_turn_id and live.turn_id != resumed.current_turn_id:
                        live.turn_id = resumed.current_turn_id
                        inbox._save(dirty=(item.message_id,))
            return
        metadata = (
            item.turn_metadata
            if item.scheduled_run_id
            or (item.kind in {"subagent_result", "subagent_advisory"} and item.turn_metadata)
            else {
                "origin": "hub_message",
                "hub_message": {
                    "message_id": item.message_id,
                    "actor": item.actor,
                    **({"source_tab_id": item.source_tab_id} if item.source_tab_id else {}),
                },
            }
        )

        message_text = item.message
        if item.kind == "subagent_advisory":
            metadata = {
                **metadata,
                "hub_message": {
                    **(
                        metadata.get("hub_message", {})
                        if isinstance(metadata.get("hub_message"), dict)
                        else {}
                    ),
                    "message_id": item.message_id,
                },
            }
            if goal_join:
                metadata = {**metadata, "goal_join": True}
        elif item.kind == "subagent_result":
            from ....services.subagent_parent_notify import refresh_subagent_wakeup_message_bounded

            metadata = {
                **metadata,
                "hub_message": {
                    **metadata.get("hub_message", {}),
                    "message_id": item.message_id,
                },
            }
            if goal_join:
                # This result belongs inside the Goal's own live turn. If that
                # turn ends before the write, the runtime parks it for the next
                # boundary instead of opening a turn that competes with the
                # Goal's dispatch.
                metadata = {**metadata, "goal_join": True}
            message_text, included_indices = refresh_subagent_wakeup_message_bounded(
                item.tab_id,
                metadata,
                item.message,
                goal_continuation=hub_goal_join,
            )
            raw_results = (metadata.get("hub_message") or {}).get("subagent_results")
            if (
                isinstance(raw_results, list)
                and len(included_indices) < len(raw_results)
                and _inbox is not None
            ):
                shrunk_meta = await _inbox.split_unincluded_subagent_entries(
                    item.message_id, included_indices
                )
                if shrunk_meta is not None:
                    metadata = {**shrunk_meta, **({"goal_join": True} if goal_join else {})}
            # The provider prompt stays in `message_text`; the durable timeline
            # keeps only display fields so a 60-KB body is never duplicated into
            # every replayed turn event.
            metadata = strip_subagent_prompt_bodies(metadata)

        # Check incarnation again inside the native send lock, then durably
        # mark possible submission immediately before touching the provider.
        async def check_target() -> None:
            answers.guard_input(f"terminal-tab-{item.tab_id}", item.turn_id)
            inbox = get_inbox()
            _require_actor(item)
            current = inbox._target(item.tab_id)
            if current.incarnation != item.incarnation or current.waiting_reason:
                raise InboxError(409, "Chat target changed before submission")

        send_kwargs: dict[str, Any] = {}
        if injectable:
            # Strict in-place path: the transport joins the live turn or parks;
            # it never cancels it.
            send_kwargs["delivery"] = "inject"
        elif idle_root_next_turn:
            # The turn guard is held only by native children: queue the next root
            # turn behind them and never abort the tree.
            send_kwargs["delivery"] = "next_turn"
        try:
            await manager.send_message(
                session,
                message_text,
                [],
                item.turn_id,
                turn_metadata=metadata,
                before_send=check_target,
                before_delivery=before_delivery,
                allow_question_answer=False,
                **send_kwargs,
            )
        except NativeSteerUnavailable as exc:
            raise InboxError(
                409,
                "Waiting for the current Chat turn",
                unaccepted=exc.authoritative_unaccepted,
            ) from exc
        except RuntimeError as exc:
            if "turn is already in flight" in str(exc):
                raise InboxError(409, "Waiting for the current Chat turn") from exc
            raise


async def _evidence(item: ChatMessageEnvelope) -> InboxEvidence:
    from ... import agent_stream as stream

    proof = await inspect_chat_delivery(
        item.tab_id,
        item.turn_id,
        legacy_errors_terminal=bool(item.scheduled_run_id and item.legacy_recovery),
    )
    if proof.state in {"completed", "failed", "cancelled"}:
        return proof
    manager = stream._tab_tailer_manager
    tailer = manager.get_tailer(f"terminal-tab-{item.tab_id}") if manager is not None else None
    transport = getattr(tailer, "native_transport", None) if tailer is not None else None
    if transport is not None and transport.turn_in_flight:
        session = stream._terminal_tab_stream_session(item.tab_id)
        if (
            manager is not None
            and session
            and await manager.active_turn_id(session) == item.turn_id
        ):
            return InboxEvidence("live", last_sequence=proof.last_sequence)
    if proof.state == "rejected":
        # Only after the live probe: a transport can report a rejected submit
        # for a turn the provider did accept and is still running.
        return proof
    if item.scheduled_run_id is None and item.state == "uncertain":
        # An ambiguous direct receipt leaves the queue only on durable proof
        # that the provider moved on: no turn is in flight and a *different*
        # newer turn already finished after this receipt lost contact. The
        # runtime turn guard is the second half of that authority, so a busy
        # provider is never mistaken for an idle one.
        runtime_idle = transport is None or not transport.turn_in_flight
        activity = await inspect_tab_turn_activity(
            item.tab_id, turn_id=item.turn_id, after_sequence=proof.last_sequence
        )
        return InboxEvidence(
            proof.state,
            provider_idle=bool(activity.idle and runtime_idle),
            newer_turn=activity.newer_turn,
        )
    return proof


def _observe_terminal(item: ChatMessageEnvelope) -> None:
    if item.kind == "subagent_result":
        from ....services import subagents as subagent_service_module

        service = subagent_service_module._service
        if service is not None:
            service.observe_parent_notification_terminal(item.message_id, item.state, item.error)


async def _withdraw_stale_advisory_if_needed(
    item: ChatMessageEnvelope,
    *,
    inbox: ChatMessageInbox | None = None,
) -> str | None:
    """Withdraw a queued ``subagent_advisory`` if the subagent recovered or finished.

    Ensures the parent Agent never receives a stale alarm for a child that has
    already resumed healthy progress, been steered/extended, or completed.
    """
    target_inbox = inbox or _inbox
    hub_meta = (item.turn_metadata or {}).get("hub_message")
    if not isinstance(hub_meta, dict):
        return None
    subagent_id = hub_meta.get("subagent_id")
    subagent_turn_id = hub_meta.get("subagent_turn_id")
    advisory_kind = hub_meta.get("advisory_kind")
    if not isinstance(subagent_id, str) or not subagent_id:
        return None

    withdraw_reason: str | None = None
    if target_inbox is not None:
        live = target_inbox.messages.get(item.message_id)
        if live is not None:
            if live.state == "cancelled":
                return live.waiting_reason or "superseded/withdrawn"
            if (live.turn_metadata or {}).get("advisory_status") == "superseded/withdrawn":
                withdraw_reason = str(
                    (live.turn_metadata or {}).get("withdrawn_reason") or "superseded"
                )

    if withdraw_reason is None:
        from ....models.subagent import SubagentTurnStatus
        from ....services import subagents as subagent_service_module

        service = subagent_service_module._service
        if service is not None:
            record = service._subagents.get(subagent_id)
            if record is not None:
                turn = next(
                    (t for t in record.turns if t.turn_id == subagent_turn_id),
                    record.turns[-1] if record.turns else None,
                )
                if record.closed or (
                    turn is not None and turn.status != SubagentTurnStatus.RUNNING
                ):
                    withdraw_reason = "subagent_turn_ended"
                elif turn is not None and turn.advisory_acknowledged:
                    withdraw_reason = f"acknowledged_by_{turn.advisory_acknowledged_by or 'parent'}"
                elif (
                    advisory_kind == "inefficiency_alert"
                    and turn is not None
                    and turn.efficiency_state == "healthy"
                ):
                    withdraw_reason = "subagent_recovered"

    if withdraw_reason is not None and target_inbox is not None:
        async with target_inbox._lock:
            live = target_inbox.messages.get(item.message_id)
            if live is not None and live.state not in {"completed", "failed", "cancelled"}:
                meta = dict(live.turn_metadata or {})
                meta["advisory_status"] = "superseded/withdrawn"
                meta["withdrawn_reason"] = withdraw_reason
                live.turn_metadata = meta
                target_inbox._change(
                    live.message_id,
                    "cancelled",
                    f"superseded/withdrawn: {withdraw_reason}",
                )
                target_inbox.wake()
    return withdraw_reason


async def enqueue_subagent_advisory(
    tab_id: str,
    *,
    subagent_id: str,
    subagent_name: str,
    turn_id: str,
    source_tab_id: str | None,
    call_id: str,
    message: str,
    label: str,
    advisory_kind: str = "inefficiency_alert",
    reason: str = "",
    inbox: ChatMessageInbox | None = None,
) -> ChatMessageReceipt:
    """Enqueue a non-terminal ``subagent_advisory`` to the parent Chat inbox.

    Strictly isolated from ``subagent_result`` lifecycle: never marks the child
    as completed or closes its tab. Supports both in-place injection when the
    parent is busy and immediate wakeup when the parent is idle.
    """
    target_inbox = inbox or get_inbox()
    actor = f"Sub-agent advisory: {subagent_name}"
    payload = ChatMessageCreate(message=message, call_id=call_id, source_tab_id=source_tab_id)
    turn_metadata: dict[str, Any] = {
        "origin": "hub_message",
        "advisory_status": "pending",
        "hub_message": {
            "actor": actor,
            "source_tab_id": source_tab_id,
            "subagent_id": subagent_id,
            "subagent_name": subagent_name,
            "subagent_turn_id": turn_id,
            "advisory_kind": advisory_kind,
            "advisory_reason": reason,
        },
    }
    return await target_inbox._enqueue(
        tab_id,
        "subagent",
        actor,
        payload,
        kind="subagent_advisory",
        label=label,
        turn_metadata=turn_metadata,
    )


async def retire_subagent_advisory(
    tab_id: str,
    *,
    subagent_id: str,
    turn_id: str | None = None,
    message_id: str | None = None,
    reason: str = "recovered",
    inbox: ChatMessageInbox | None = None,
) -> int:
    """Mark any undelivered ``subagent_advisory`` for ``subagent_id`` as superseded/withdrawn.

    Called automatically when a subagent self-recovers to healthy progress, is
    steered/extended/cancelled, or finishes before the parent consumed the alert.
    """
    target_inbox = inbox or _inbox
    if target_inbox is None:
        return 0
    retired = 0
    async with target_inbox._lock:
        if target_inbox._closing:
            return 0
        candidates = (
            [target_inbox.messages[message_id]]
            if message_id and message_id in target_inbox.messages
            else [
                m
                for m in target_inbox.messages.values()
                if m.tab_id == tab_id and m.kind == "subagent_advisory"
            ]
        )
        for item in candidates:
            if (
                item.tab_id != tab_id
                or item.kind != "subagent_advisory"
                or item.state not in {"queued", "waiting"}
                or item.submission_started
            ):
                continue
            hub_meta = (item.turn_metadata or {}).get("hub_message")
            if not isinstance(hub_meta, dict):
                continue
            if hub_meta.get("subagent_id") != subagent_id:
                continue
            if turn_id is not None and hub_meta.get("subagent_turn_id") != turn_id:
                continue
            meta = dict(item.turn_metadata or {})
            meta["advisory_status"] = "superseded/withdrawn"
            meta["withdrawn_reason"] = reason
            item.turn_metadata = meta
            target_inbox._change(
                item.message_id,
                "cancelled",
                f"superseded/withdrawn: {reason}",
            )
            retired += 1
        if retired:
            target_inbox.wake()
    return retired


def get_inbox() -> ChatMessageInbox:
    global _inbox
    if _inbox is None:
        _inbox = ChatMessageInbox(
            resolve_runtime_home() / "chat_messages.json", _target, _submit, _evidence
        )
    from ....services.agent_stream.question_answers import answers

    _inbox.on_terminal = _observe_terminal
    _inbox.answer_submit = answers.submit
    _inbox.question_tick = answers.tick
    return _inbox


async def start_inbox() -> None:
    global _inbox
    from ... import agent_stream as stream

    if _inbox is None:
        _inbox = await asyncio.to_thread(
            ChatMessageInbox,
            resolve_runtime_home() / "chat_messages.json",
            _target,
            _submit,
            _evidence,
        )
    # Import persisted legacy occurrences before the coordinator can submit.
    stream.workspace_manager._admit_scheduled_intents()
    await get_inbox().start()
    stream.workspace_manager._scheduled_chat_recovery_pending = False


async def stop_inbox() -> None:
    global _inbox
    if _inbox is not None:
        await _inbox.stop()
        _inbox = None


async def observe_completion(event: AgentStreamEvent) -> None:
    if _inbox is not None and event.type == AgentStreamEventType.TURN_COMPLETED and event.turn_id:
        if not event.payload.get("delivery_rejected"):
            await _inbox.completed(
                event.tab_id,
                event.turn_id,
                str(event.payload.get("status")),
                steered=bool(event.payload.get("steered")),
            )


def register_message_routes(router: APIRouter) -> None:
    def inbox() -> ChatMessageInbox:
        try:
            return get_inbox()
        except Exception as exc:
            raise HTTPException(503, "Chat message inbox unavailable") from exc

    @router.post("/tabs/{tab_id}/messages", response_model=ChatMessageReceipt, status_code=202)
    async def enqueue(
        tab_id: str, payload: ChatMessageCreate, user: User = Depends(get_current_user)
    ) -> ChatMessageReceipt:
        try:
            return await inbox().enqueue(
                tab_id,
                user.open_id,
                "local CLI" if user.open_id == "local" else user.name,
                payload,
                email=user.email,
            )
        except InboxError as exc:
            raise HTTPException(exc.status, exc.detail) from exc

    @router.get("/tabs/{tab_id}/messages")
    async def list_messages(
        tab_id: str, user: User = Depends(get_current_user)
    ) -> dict[str, list[ChatMessageReceipt]]:
        return {"messages": await inbox().list(tab_id, user.open_id)}

    @router.get("/tabs/{tab_id}/messages/{message_id}", response_model=ChatMessageReceipt)
    async def status(
        tab_id: str, message_id: str, user: User = Depends(get_current_user)
    ) -> ChatMessageReceipt:
        try:
            return await inbox().get(tab_id, message_id, user.open_id)
        except InboxError as exc:
            raise HTTPException(exc.status, exc.detail) from exc

    @router.delete("/tabs/{tab_id}/messages/{message_id}", response_model=ChatMessageReceipt)
    async def cancel(
        tab_id: str, message_id: str, user: User = Depends(get_current_user)
    ) -> ChatMessageReceipt:
        try:
            return await inbox().cancel(tab_id, message_id, user.open_id)
        except InboxError as exc:
            raise HTTPException(exc.status, exc.detail) from exc

    @router.post(
        "/tabs/{tab_id}/messages/{message_id}/dismiss",
        response_model=ChatMessageReceipt,
        status_code=200,
    )
    async def dismiss(
        tab_id: str, message_id: str, user: User = Depends(get_current_user)
    ) -> ChatMessageReceipt:
        try:
            return await inbox().dismiss(tab_id, message_id, user.open_id)
        except InboxError as exc:
            raise HTTPException(exc.status, exc.detail) from exc

    @router.post(
        "/tabs/{tab_id}/messages/{message_id}/retry",
        response_model=ChatMessageReceipt,
        status_code=202,
    )
    async def retry(
        tab_id: str, message_id: str, user: User = Depends(get_current_user)
    ) -> ChatMessageReceipt:
        try:
            return await inbox().retry(tab_id, message_id, user.open_id)
        except InboxError as exc:
            raise HTTPException(exc.status, exc.detail) from exc
