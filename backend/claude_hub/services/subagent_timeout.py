"""Bounded, activity-aware time budget for one external Chat turn.

A fixed wall clock cannot tell a busy turn from a stuck one: a subagent that is
merging files and running test rounds loses its work when the clock runs out
seconds before it would have answered, while a genuinely hung turn keeps the
same budget. This controller replaces the single deadline with three rules:

- a **renewal**: while the turn emits real model or tool output, its deadline
  moves forward in bounded steps up to a hard ceiling;
- a **stall detector**: model silence or a tool call far beyond any plausible
  runtime pulls the deadline in, so a stuck turn ends early instead of late;
- a **wind-down**: shortly before the final deadline the adapter asks the model
  once to stop starting work and write its summary.

All arithmetic is pure and driven by injected monotonic timestamps, so the
policy is unit-testable without a provider, a clock, or a running server.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, Literal, Optional, Protocol, Set, Tuple

from ..models.subagent import (
    SUBAGENT_MAX_TIMEOUT_SECONDS,
    SUBAGENT_RENEWAL_MIN_BASE_SECONDS,
    SUBAGENT_WINDDOWN_LEAD_SECONDS,
    SUBAGENT_WINDDOWN_MIN_BASE_SECONDS,
    Subagent,
    SubagentTurn,
    SubagentTurnStatus,
    utc_now,
)

# A turn proves it is still working this often; a renewal may then extend it.
SUBAGENT_RENEWAL_CHECK_WINDOW_SECONDS = 300.0
SUBAGENT_RENEWAL_IDLE_GRACE_SECONDS = 180.0
SUBAGENT_RENEWAL_STEP_SECONDS = 600.0
# Total extra time any one turn may earn, whatever its initial budget.
SUBAGENT_MAX_TOTAL_EXTENSION_SECONDS = 3_600.0
# Model silence and an open tool call have different plausible durations.
SUBAGENT_NO_PROGRESS_STALL_SECONDS = 600.0
SUBAGENT_TOOL_STALL_SECONDS = 1_200.0
SUBAGENT_TOOL_INFLIGHT_PROGRESS_MAX_SECONDS = 900.0
SUBAGENT_MIN_BUDGET_FOR_STALL_DETECTION_SECONDS = 600.0
# How often the wait loop re-reads the progress snapshot.
SUBAGENT_PROGRESS_POLL_SECONDS = 15.0

# Pathological efficiency states that pause blind auto-renewal and trigger
# Tier-1 self-rescue followed by Tier-2 parent escalation.
PATHOLOGICAL_EFFICIENCY_STATES = frozenset(
    {"error_loop", "exact_repeat", "ping_pong", "polling_blocked"}
)
SUBAGENT_TIER1_OBSERVATION_SECONDS = 120.0
SUBAGENT_TIER1_UNSUPPORTED_OBSERVATION_SECONDS = 60.0
SUBAGENT_PARENT_RESPONSE_TIMEOUT_SECONDS = 300.0
SUBAGENT_ADVISORY_COOLDOWN_SECONDS = 300.0
SUBAGENT_MILESTONE_RENEWAL_THRESHOLD = 2
SUBAGENT_MAX_ADVISORIES_PER_TURN = 2

SUBAGENT_WINDDOWN_PROMPT = (
    "Time budget notice: fewer than two minutes remain in this subagent turn and "
    "no further automatic extension is available. Do not start new file edits, "
    "broad searches, or long test suites. Finish any check already running, leave "
    "the working tree in a clean or clearly described state, and answer now with: "
    "(1) what you completed and verified, (2) any uncommitted or partial work on "
    "disk, (3) the exact next command or step that finishes the task."
)


def build_tier1_self_nudge(efficiency_state: str, reason: Optional[str] = None) -> str:
    """Build a concise, state-specific in-flight self-correction prompt (Tier 1)."""
    detail = f" ({reason})" if reason else ""
    if efficiency_state == "exact_repeat":
        return (
            f"Self-check notice{detail}: you have repeated the exact same tool call "
            "multiple times without new progress. Stop repeating that call, inspect why "
            "the prior output did not advance the task, and try a different approach."
        )
    if efficiency_state == "ping_pong":
        return (
            f"Self-check notice{detail}: you are alternating between the same two calls "
            "with no edits or new files. Step back, re-evaluate your hypothesis, and "
            "either apply a concrete change or report the blocker."
        )
    if efficiency_state == "error_loop":
        return (
            f"Self-check notice{detail}: multiple consecutive tool calls have failed. "
            "Pause and diagnose the root cause of the failure instead of retrying the "
            "same command pattern, or summarize the exact blocker clearly."
        )
    if efficiency_state == "polling_blocked":
        return (
            f"Self-check notice{detail}: a large share of this turn has been spent "
            "blocked in wait/sleep polling without new output. Avoid blocking waits; "
            "check status once and either proceed with independent work or report the "
            "exact state and wait handle."
        )
    return (
        f"Self-check notice{detail}: no new progress was observed recently. "
        "Re-evaluate your next step and focus on concrete progress or concise reporting."
    )


@dataclass(frozen=True)
class TurnProgressSnapshot:
    """Read-only view of a live turn's genuine activity, from the session tailer."""

    last_activity_at: Optional[float] = None
    active_tool_calls: int = 0
    latest_tool_started_at: Optional[float] = None
    active_subagent_threads: int = 0
    blocking_approvals: int = 0
    # A provider capacity queue or a scheduled retry sleep is neither model
    # silence nor a hung tool: the turn is waiting, not stuck.
    waiting_for_capacity: bool = False
    # Live O(1) efficiency state from LiveEfficiencyTracker.
    efficiency_state: str = "healthy"
    advisory_reason: Optional[str] = None
    novel_progress_count: int = 0
    tool_calls_total: int = 0
    unique_call_ratio: float = 1.0
    err_streak: int = 0
    poll_blocked_seconds: float = 0.0
    last_call_input_tokens: Optional[int] = None
    recent_steps_brief: Tuple[str, ...] = ()
    can_steer_in_place: bool = True

    def is_fresh(self, now: float, idle_grace_seconds: float) -> bool:
        if self.blocking_approvals:
            return True
        stamp = self.last_activity_at
        if stamp is not None and (now - stamp) <= idle_grace_seconds:
            return True
        # A long test run or a child agent emits no model output while it works;
        # its own start time keeps it credible for a bounded window.
        if self.active_tool_calls or self.active_subagent_threads:
            started = self.latest_tool_started_at or stamp
            if (
                started is not None
                and (now - started) <= SUBAGENT_TOOL_INFLIGHT_PROGRESS_MAX_SECONDS
            ):
                return True
        return False

    def stalled(self, now: float, *, no_progress_seconds: float, tool_seconds: float) -> bool:
        if self.blocking_approvals or self.waiting_for_capacity:
            return False
        if self.active_tool_calls or self.active_subagent_threads:
            if self.latest_tool_started_at is None:
                return False
            return (now - self.latest_tool_started_at) > tool_seconds
        stamp = self.last_activity_at
        return stamp is not None and (now - stamp) > no_progress_seconds


@dataclass(frozen=True)
class DeadlineDecision:
    """What the wait loop should do at ``now``."""

    wait_seconds: float
    expired: bool
    wind_down: bool
    effective_deadline: float
    renewal_count: int
    stalled: bool
    self_nudge_prompt: Optional[str] = None
    self_nudge_reason: Optional[str] = None
    parent_advisory_kind: Optional[Literal["inefficiency_alert", "milestone_check"]] = None
    parent_advisory_reason: Optional[str] = None
    withdraw_advisory: bool = False
    pause_auto_renew: bool = False


BudgetCallback = Callable[[float, int, bool], None]
"""``(effective_timeout_seconds, renewal_count, wind_down_issued) -> None``."""
ParentAdvisoryCallback = Callable[
    [Literal["inefficiency_alert", "milestone_check"], str, TurnProgressSnapshot],
    Awaitable[None],
]
WithdrawAdvisoryCallback = Callable[[str], Awaitable[None]]
EscalationStateCallback = Callable[[str, bool, Optional[datetime], bool, Optional[str]], None]
"""``(efficiency_state, pause_auto_renew, escalated_at, acknowledged, acknowledged_by) -> None``."""


class TurnDeadlineController:
    """Bounded activity-aware deadline for one turn.

    ``initial_timeout_seconds`` is the caller's budget. It is also the base for
    the renewal step, the check window and the hard ceiling, so a two-minute
    budget cannot quietly become an hour.
    """

    def __init__(
        self,
        initial_timeout_seconds: float,
        *,
        started_at: Optional[float] = None,
        on_budget_change: Optional[BudgetCallback] = None,
        max_timeout_seconds: float = SUBAGENT_MAX_TIMEOUT_SECONDS,
        check_window_seconds: Optional[float] = None,
        idle_grace_seconds: Optional[float] = None,
        extension_step_seconds: Optional[float] = None,
        max_total_extension_seconds: Optional[float] = None,
        wind_down_lead_seconds: Optional[float] = None,
        has_parent: bool = True,
        tier1_observation_seconds: float = SUBAGENT_TIER1_OBSERVATION_SECONDS,
        parent_response_timeout_seconds: float = SUBAGENT_PARENT_RESPONSE_TIMEOUT_SECONDS,
        on_parent_advisory: Optional[ParentAdvisoryCallback] = None,
        on_withdraw_advisory: Optional[WithdrawAdvisoryCallback] = None,
        on_escalation_state_change: Optional[EscalationStateCallback] = None,
    ) -> None:
        if initial_timeout_seconds <= 0:
            raise ValueError("initial_timeout_seconds must be positive")
        self.initial_timeout_seconds = float(initial_timeout_seconds)
        self.started_at = time.monotonic() if started_at is None else started_at
        self.deadline = self.started_at + self.initial_timeout_seconds
        self.renewal_count = 0
        self.wind_down_issued = False
        self._on_budget_change = on_budget_change
        self.has_parent = has_parent
        self._tier1_observation_seconds = float(tier1_observation_seconds)
        self._parent_response_timeout_seconds = float(parent_response_timeout_seconds)
        self.on_parent_advisory = on_parent_advisory
        self.on_withdraw_advisory = on_withdraw_advisory
        self._on_escalation_state_change = on_escalation_state_change

        # Efficiency-aware escalation state.
        self.pause_auto_renew: bool = False
        self._pause_locked_by_unresponsive_parent: bool = False
        self.last_efficiency_state: str = "healthy"
        self.tier1_nudge_issued_at: Optional[float] = None
        self.tier1_nudge_accepted: bool = True
        self.tier1_baseline_progress: int = 0
        self.tier1_state: Optional[str] = None
        self.advisory_escalated_at: Optional[float] = None
        self.advisory_escalated_wall_at: Optional[datetime] = None
        self.advisory_acknowledged: bool = False
        self.advisory_acknowledged_by: Optional[str] = None
        self.advisory_count: int = 0
        self.last_advisory_at: Optional[float] = None
        self.milestone_advisory_sent: bool = False
        self.parent_advisory_pending: bool = False
        self._explicit_extend_grace_until: Optional[float] = None

        self._renewable = self.initial_timeout_seconds >= SUBAGENT_RENEWAL_MIN_BASE_SECONDS
        self._check_window = (
            min(SUBAGENT_RENEWAL_CHECK_WINDOW_SECONDS, 0.25 * self.initial_timeout_seconds)
            if check_window_seconds is None
            else check_window_seconds
        )
        self._idle_grace = (
            min(SUBAGENT_RENEWAL_IDLE_GRACE_SECONDS, 0.25 * self.initial_timeout_seconds)
            if idle_grace_seconds is None
            else idle_grace_seconds
        )
        self._step = (
            min(SUBAGENT_RENEWAL_STEP_SECONDS, 0.5 * self.initial_timeout_seconds)
            if extension_step_seconds is None
            else extension_step_seconds
        )
        self._max_extension = (
            min(SUBAGENT_MAX_TOTAL_EXTENSION_SECONDS, self.initial_timeout_seconds)
            if max_total_extension_seconds is None
            else max_total_extension_seconds
        )
        self._wind_down_lead = (
            min(SUBAGENT_WINDDOWN_LEAD_SECONDS, 0.15 * self.initial_timeout_seconds)
            if wind_down_lead_seconds is None
            else wind_down_lead_seconds
        )
        self.hard_ceiling = self.started_at + min(
            max_timeout_seconds, self.initial_timeout_seconds + self._max_extension
        )

    # ── read side ────────────────────────────────────────────────────────

    @property
    def effective_timeout_seconds(self) -> float:
        """Total budget from turn start, including every renewal so far."""
        return self.deadline - self.started_at

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def remaining(self, now: float) -> float:
        return max(0.0, self.deadline - now)

    @property
    def renewable(self) -> bool:
        return self._renewable

    @property
    def wind_down_enabled(self) -> bool:
        return self._renewable and (
            self.initial_timeout_seconds >= SUBAGENT_WINDDOWN_MIN_BASE_SECONDS
        )

    def snapshot(self) -> tuple[float, int, bool]:
        return (self.effective_timeout_seconds, self.renewal_count, self.wind_down_issued)

    def _publish(self) -> None:
        if self._on_budget_change is not None:
            try:
                self._on_budget_change(*self.snapshot())
            except Exception:  # a projection callback must never break the wait
                pass

    def _publish_escalation(self) -> None:
        if self._on_escalation_state_change is not None:
            try:
                self._on_escalation_state_change(
                    self.last_efficiency_state,
                    self.pause_auto_renew,
                    self.advisory_escalated_wall_at,
                    self.advisory_acknowledged,
                    self.advisory_acknowledged_by,
                )
            except Exception:
                pass

    def note_tier1_nudge_result(self, accepted: bool) -> None:
        """Record whether the provider accepted the Tier-1 in-place self-correction nudge."""
        self.tier1_nudge_accepted = bool(accepted)

    def acknowledge_parent_action(
        self,
        action: Literal["steer", "extend", "cancel"],
        now: Optional[float] = None,
        *,
        unlock_renewal: bool = True,
    ) -> None:
        """Mark the current escalation as handled by the parent Agent (or user)."""
        _ = time.monotonic() if now is None else now
        self.advisory_acknowledged = True
        self.advisory_acknowledged_by = action
        self.parent_advisory_pending = False
        if action in {"steer", "extend"} and unlock_renewal:
            self.pause_auto_renew = False
            self._pause_locked_by_unresponsive_parent = False
            self.tier1_nudge_issued_at = None
            self.tier1_state = None
            self.advisory_escalated_at = None
            self.last_efficiency_state = "healthy"
        self._publish_escalation()

    def extend_budget(
        self,
        extra_minutes: float,
        now: Optional[float] = None,
        *,
        max_timeout_seconds: float = SUBAGENT_MAX_TIMEOUT_SECONDS,
    ) -> float:
        """Explicitly extend the turn deadline, clear pause_auto_renew, and acknowledge."""
        if extra_minutes <= 0:
            raise ValueError("extra_minutes must be positive")
        current = time.monotonic() if now is None else now
        extra_seconds = float(extra_minutes) * 60.0
        base = max(self.deadline, current)
        absolute_cap = self.started_at + float(max_timeout_seconds)
        self.deadline = min(absolute_cap, base + extra_seconds)
        self.hard_ceiling = min(absolute_cap, max(self.hard_ceiling, self.deadline))
        if (self.deadline - current) > self._wind_down_lead:
            self.wind_down_issued = False
        self._explicit_extend_grace_until = current + min(extra_seconds, 600.0)
        self.acknowledge_parent_action("extend", now=current)
        self._publish()
        return self.effective_timeout_seconds

    # ── policy ───────────────────────────────────────────────────────────

    def evaluate(
        self,
        now: float,
        progress: Optional[TurnProgressSnapshot],
        *,
        wind_down_issued: Optional[bool] = None,
    ) -> DeadlineDecision:
        """Return the next wait step, whether to wind down, and any tiered escalation action."""
        if wind_down_issued is not None:
            self.wind_down_issued = bool(wind_down_issued)
        stalled = False
        changed = False
        escalation_changed = False
        self_nudge_prompt: Optional[str] = None
        self_nudge_reason: Optional[str] = None
        parent_advisory_kind: Optional[Literal["inefficiency_alert", "milestone_check"]] = None
        parent_advisory_reason: Optional[str] = None
        withdraw_advisory = False

        eff_state = progress.efficiency_state if progress is not None else "healthy"
        if eff_state != self.last_efficiency_state:
            self.last_efficiency_state = eff_state
            escalation_changed = True
        is_pathological = eff_state in PATHOLOGICAL_EFFICIENCY_STATES

        # Check recovery from Tier-1 observation or pending Tier-2 advisory.
        if progress is not None and (
            self.tier1_nudge_issued_at is not None or self.parent_advisory_pending
        ):
            if not is_pathological:
                self.tier1_nudge_issued_at = None
                self.tier1_state = None
                if self.parent_advisory_pending:
                    withdraw_advisory = True
                    self.parent_advisory_pending = False
                    self.advisory_escalated_at = None
                if not self._pause_locked_by_unresponsive_parent:
                    self.pause_auto_renew = False
                escalation_changed = True
            elif progress.novel_progress_count > self.tier1_baseline_progress:
                # Partial progress while still pathological: advance baseline and
                # refresh the observation clock without re-emitting Tier-1 nudge
                # on the same tick.
                self.tier1_baseline_progress = progress.novel_progress_count
                if self.tier1_nudge_issued_at is not None:
                    self.tier1_nudge_issued_at = now
                if self.parent_advisory_pending:
                    withdraw_advisory = True
                    self.parent_advisory_pending = False
                    self.advisory_escalated_at = None
                escalation_changed = True

        # Check 5-minute parent non-response fallback: lock pause_auto_renew
        # permanently for this escalation so the turn naturally reaches wind_down
        # and salvage on its remaining budget (never violently hard-killing).
        if (
            self.advisory_escalated_at is not None
            and not self.advisory_acknowledged
            and (now - self.advisory_escalated_at) >= self._parent_response_timeout_seconds
            and not self._pause_locked_by_unresponsive_parent
        ):
            self.pause_auto_renew = True
            self._pause_locked_by_unresponsive_parent = True
            escalation_changed = True

        # Handle active pathological state (Tier 1 -> Tier 2).
        if progress is not None and is_pathological:
            if self.tier1_nudge_issued_at is None and self.advisory_escalated_at is None:
                self.tier1_nudge_issued_at = now
                self.tier1_baseline_progress = progress.novel_progress_count
                self.tier1_state = eff_state
                if progress.can_steer_in_place:
                    self.tier1_nudge_accepted = True
                    self_nudge_reason = progress.advisory_reason or eff_state
                    self_nudge_prompt = build_tier1_self_nudge(eff_state, progress.advisory_reason)
                else:
                    self.tier1_nudge_accepted = False
                escalation_changed = True
            elif (
                self.tier1_nudge_issued_at is not None
                and self.advisory_escalated_at is None
                and progress.novel_progress_count <= self.tier1_baseline_progress
            ):
                obs_window = (
                    self._tier1_observation_seconds
                    if self.tier1_nudge_accepted
                    else min(
                        self._tier1_observation_seconds,
                        SUBAGENT_TIER1_UNSUPPORTED_OBSERVATION_SECONDS,
                    )
                )
                if (now - self.tier1_nudge_issued_at) >= obs_window:
                    if not self.has_parent:
                        # Orphan subagent with no parent to escalate to: lock
                        # pause_auto_renew so remaining budget winds down cleanly.
                        self.pause_auto_renew = True
                        self._pause_locked_by_unresponsive_parent = True
                        self.advisory_escalated_at = now
                        self.advisory_escalated_wall_at = utc_now()
                        escalation_changed = True
                    elif self.advisory_count < SUBAGENT_MAX_ADVISORIES_PER_TURN and (
                        self.last_advisory_at is None
                        or (now - self.last_advisory_at) >= SUBAGENT_ADVISORY_COOLDOWN_SECONDS
                    ):
                        parent_advisory_kind = "inefficiency_alert"
                        parent_advisory_reason = progress.advisory_reason or eff_state
                        self.advisory_escalated_at = now
                        self.advisory_escalated_wall_at = utc_now()
                        self.last_advisory_at = now
                        self.advisory_count += 1
                        self.advisory_acknowledged = False
                        self.advisory_acknowledged_by = None
                        self.parent_advisory_pending = True
                        escalation_changed = True

        # Activity-based auto-renewal: paused on pathological states or when locked
        # by pause_auto_renew; healthy heavy tasks keep renewing normally!
        remaining = self.deadline - now
        extend_grace_active = (
            self._explicit_extend_grace_until is not None
            and now < self._explicit_extend_grace_until
        )
        can_auto_renew = (
            self._renewable
            and not self.pause_auto_renew
            and (not is_pathological or extend_grace_active)
        )
        if (
            can_auto_renew
            and remaining <= self._check_window
            and self.deadline < self.hard_ceiling
            and progress is not None
            and progress.is_fresh(now, self._idle_grace)
        ):
            self.deadline = min(self.hard_ceiling, self.deadline + self._step)
            self.renewal_count += 1
            changed = True
            remaining = self.deadline - now
            if (
                self.has_parent
                and not is_pathological
                and not self.milestone_advisory_sent
                and self.renewal_count >= SUBAGENT_MILESTONE_RENEWAL_THRESHOLD
                and self.advisory_count < SUBAGENT_MAX_ADVISORIES_PER_TURN
                and parent_advisory_kind is None
            ):
                parent_advisory_kind = "milestone_check"
                parent_advisory_reason = (
                    f"healthy long-running task reached renewal #{self.renewal_count}"
                )
                self.milestone_advisory_sent = True
                self.last_advisory_at = now
                self.advisory_count += 1
                escalation_changed = True
        if (
            self._renewable
            and self.initial_timeout_seconds >= SUBAGENT_MIN_BUDGET_FOR_STALL_DETECTION_SECONDS
            and progress is not None
            and remaining > self._wind_down_lead
            and progress.stalled(
                now,
                no_progress_seconds=SUBAGENT_NO_PROGRESS_STALL_SECONDS,
                tool_seconds=SUBAGENT_TOOL_STALL_SECONDS,
            )
        ):
            self.deadline = min(self.deadline, now + self._wind_down_lead)
            stalled = True
            changed = True
            remaining = self.deadline - now
        if changed:
            self._publish()
        if escalation_changed:
            self._publish_escalation()
        if remaining <= 0:
            return DeadlineDecision(
                wait_seconds=0.0,
                expired=True,
                wind_down=False,
                effective_deadline=self.deadline,
                renewal_count=self.renewal_count,
                stalled=stalled,
                withdraw_advisory=withdraw_advisory,
                pause_auto_renew=self.pause_auto_renew,
            )
        wind_down = (
            self.wind_down_enabled
            and not self.wind_down_issued
            and remaining <= self._wind_down_lead
        )
        if wind_down:
            # Latch before returning: at most one wind-down per turn, even if
            # the caller's steer attempt fails.
            self.wind_down_issued = True
            self._publish()
        return DeadlineDecision(
            wait_seconds=max(0.01, min(remaining, SUBAGENT_PROGRESS_POLL_SECONDS)),
            expired=False,
            wind_down=wind_down,
            effective_deadline=self.deadline,
            renewal_count=self.renewal_count,
            stalled=stalled,
            self_nudge_prompt=self_nudge_prompt,
            self_nudge_reason=self_nudge_reason,
            parent_advisory_kind=parent_advisory_kind,
            parent_advisory_reason=parent_advisory_reason,
            withdraw_advisory=withdraw_advisory,
            pause_auto_renew=self.pause_auto_renew,
        )


class RetentionHost(Protocol):
    """The subagent-service operations the retention reaper needs."""

    _retain_tasks: Dict[str, "asyncio.Task[None]"]
    _closing: Set[str]

    def _track(self, coro: Awaitable[Any], name: str) -> "asyncio.Task[Any]": ...

    def _keyed(self, key: str) -> AbstractAsyncContextManager[None]: ...

    async def _close(self, record: Subagent, reason: str) -> bool: ...


def build_deadline_controller(
    turn: SubagentTurn,
    *,
    on_change: Optional[BudgetCallback] = None,
    has_parent: bool = True,
    on_parent_advisory: Optional[ParentAdvisoryCallback] = None,
    on_withdraw_advisory: Optional[WithdrawAdvisoryCallback] = None,
    on_escalation_state_change: Optional[EscalationStateCallback] = None,
) -> TurnDeadlineController:
    """Create the budget for one turn from the caller's requested limit."""
    return TurnDeadlineController(
        turn.initial_timeout_seconds or turn.timeout_seconds,
        on_budget_change=on_change,
        has_parent=has_parent,
        on_parent_advisory=on_parent_advisory,
        on_withdraw_advisory=on_withdraw_advisory,
        on_escalation_state_change=on_escalation_state_change,
    )


def schedule_retention_reaper(service: RetentionHost, record: Subagent, turn_id: str) -> None:
    """Track one record's post-timeout lease so it archives itself on expiry."""
    retain_until = record.retain_until
    if retain_until is None:
        return
    existing = service._retain_tasks.pop(record.id, None)
    if existing is not None:
        existing.cancel()
    service._retain_tasks[record.id] = service._track(
        close_after_retention(service, record, turn_id, retain_until),
        f"subagent-retain-{record.id}",
    )


async def close_after_retention(
    service: RetentionHost, record: Subagent, turn_id: str, retain_until: datetime
) -> None:
    """Archive a timed-out subagent once nobody resumed it inside the lease.

    Runs under the same per-subagent lock as a resume, so a caller either
    revives the turn or the tab is archived, never both.
    """
    delay = (retain_until - utc_now()).total_seconds()
    if delay > 0:
        await asyncio.sleep(delay)
    async with service._keyed(f"turns:{record.id}"):
        if record.closed or record.id in service._closing:
            return
        if record.retain_until != retain_until:
            return  # resumed, or timed out again with a fresh lease
        if not record.turns or record.turns[-1].turn_id != turn_id:
            return
        if any(item.status == SubagentTurnStatus.RUNNING for item in record.turns):
            return
        record.retain_until = None
        service._retain_tasks.pop(record.id, None)
        await service._close(record, "turn timed out and was not resumed")
