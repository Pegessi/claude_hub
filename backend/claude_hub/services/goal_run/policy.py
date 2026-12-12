"""Lifecycle guards for Chat Goals.

Sub-agent delivery follows a guidance-first policy with only a narrow set of
hard rules: Hub blocks background sub-agent handoffs only when delivery would
corrupt a live protocol turn or override an explicit human decision
(``strict_review_in_progress``, unapproved ``plan_first`` approval, true
``strict_review`` / ``strict_review_push`` decision blocks, or a non-steerable
/ protocol-isolated turn lane). All other pauses allow async handoffs by default.
"""

from __future__ import annotations

from ...models.goal_run import (
    GOAL_STRICT_REVIEW_HARD_MAX_ROUNDS,
    TERMINAL_GOAL_STATUSES,
    GoalBlockedReason,
    GoalDispatchState,
    GoalRun,
    GoalRunStatus,
)
from ..goal_signals import MISSING_GOAL_SIGNAL_MESSAGE

_STRICT_REVIEW_BLOCK_PREFIX = "Strict cross-review "
_STRICT_PUSH_BLOCK_PREFIX = "Automatic branch push could not verify"


class GoalPolicyError(ValueError):
    pass


def _enum_value(raw: object) -> str | None:
    if raw is None:
        return None
    val = getattr(raw, "value", raw)
    return val if isinstance(val, str) else None


def ensure_unfinished(goal: GoalRun) -> None:
    if goal.status in TERMINAL_GOAL_STATUSES:
        raise GoalPolicyError(f"goal is already {goal.status.value}")


def can_complete_protocol_failure(goal: GoalRun) -> bool:
    """Recognize only the legacy protocol failure, not an execution failure."""
    return (
        goal.execution_owner == "hub_managed"
        and goal.status == GoalRunStatus.FAILED
        and goal.status_message == MISSING_GOAL_SIGNAL_MESSAGE
        and goal.dispatch_state == GoalDispatchState.IDLE
        and goal.current_turn_id is None
        and goal.pending_step_id is None
        and not goal.strict_review_in_progress
    )


def goal_blocks_for_plan_approval(goal: object) -> bool:
    """Return True when a Hub Goal is still waiting on plan scope approval."""
    if getattr(goal, "execution_owner", "hub_managed") == "provider_native":
        return False
    status = _enum_value(getattr(goal, "status", None))
    if status not in {"active", "blocked"}:
        return False
    reason = _enum_value(getattr(goal, "blocked_reason", None))
    if reason == GoalBlockedReason.PLAN_APPROVAL.value:
        return True
    return bool(getattr(goal, "plan_first", False)) and (
        bool(getattr(goal, "plan_pending", False))
        or (
            getattr(goal, "plan", None) is not None
            and not bool(getattr(goal, "plan_answered", False))
        )
    )


def _legacy_strict_review_push_blocked(goal: object) -> bool:
    message = str(getattr(goal, "status_message", None) or "")
    if message.startswith(_STRICT_PUSH_BLOCK_PREFIX):
        return True
    push_attempts = int(getattr(goal, "strict_review_push_attempts", 0) or 0)
    return bool(getattr(goal, "strict_review_push_branch", False)) and (
        push_attempts >= GOAL_STRICT_REVIEW_HARD_MAX_ROUNDS
    )


def _legacy_strict_review_decision_blocked(goal: object) -> bool:
    if _legacy_strict_review_push_blocked(goal):
        return True
    message = str(getattr(goal, "status_message", None) or "")
    if message.startswith(_STRICT_REVIEW_BLOCK_PREFIX):
        return True
    rounds = int(getattr(goal, "strict_review_rounds", 0) or 0)
    max_rounds = int(getattr(goal, "strict_review_max_rounds", 0) or 0)
    return rounds > 0 and max_rounds > 0 and rounds >= max_rounds


def goal_blocks_for_review_decision(goal: object) -> bool:
    """Return True only when a blocked Hub Goal awaits a strict-review or push decision.

    Enabling ``strict_review`` on a Goal does not make every ``blocked`` pause a
    review decision: a worker pausing for background sub-agents, external input,
    or signal-recovery exhaustion must remain distinguishable from a strict
    review impasse, round-limit block, review error, or unverifiable push.
    """
    if getattr(goal, "execution_owner", "hub_managed") == "provider_native":
        return False
    if _enum_value(getattr(goal, "status", None)) != GoalRunStatus.BLOCKED.value:
        return False
    reason = _enum_value(getattr(goal, "blocked_reason", None))
    if reason is not None:
        return reason in {
            GoalBlockedReason.STRICT_REVIEW.value,
            GoalBlockedReason.STRICT_REVIEW_PUSH.value,
        }
    if not bool(getattr(goal, "strict_review", False)):
        return False
    return _legacy_strict_review_decision_blocked(goal)


def goal_review_decision_wait_reason(goal: object) -> str:
    """Human-facing inbox wait reason for a review/push-blocked Goal."""
    reason = _enum_value(getattr(goal, "blocked_reason", None))
    if reason == GoalBlockedReason.STRICT_REVIEW_PUSH.value or (
        reason is None and _legacy_strict_review_push_blocked(goal)
    ):
        return "Waiting for the Goal's branch push decision"
    return "Waiting for the Goal's review decision"


def goal_waits_for_subagents(goal: object) -> bool:
    """Return True when a blocked Hub Goal parked specifically for background sub-agents."""
    if getattr(goal, "execution_owner", "hub_managed") == "provider_native":
        return False
    if _enum_value(getattr(goal, "status", None)) != GoalRunStatus.BLOCKED.value:
        return False
    if (
        _enum_value(getattr(goal, "blocked_reason", None))
        != GoalBlockedReason.WAITING_SUBAGENTS.value
    ):
        return False
    if _enum_value(getattr(goal, "dispatch_state", None)) != GoalDispatchState.IDLE.value:
        return False
    if bool(getattr(goal, "strict_review_in_progress", False)):
        return False
    if bool(getattr(goal, "resume_after_turn", False)):
        return False
    if goal_blocks_for_plan_approval(goal) or goal_blocks_for_review_decision(goal):
        return False
    return True
