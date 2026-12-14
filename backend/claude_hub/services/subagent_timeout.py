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
from typing import Any, Awaitable, Callable, Dict, Optional, Protocol, Set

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

SUBAGENT_WINDDOWN_PROMPT = (
    "Time budget notice: fewer than two minutes remain in this subagent turn and "
    "no further automatic extension is available. Do not start new file edits, "
    "broad searches, or long test suites. Finish any check already running, leave "
    "the working tree in a clean or clearly described state, and answer now with: "
    "(1) what you completed and verified, (2) any uncommitted or partial work on "
    "disk, (3) the exact next command or step that finishes the task."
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


BudgetCallback = Callable[[float, int, bool], None]
"""``(effective_timeout_seconds, renewal_count, wind_down_issued) -> None``."""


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
    ) -> None:
        if initial_timeout_seconds <= 0:
            raise ValueError("initial_timeout_seconds must be positive")
        self.initial_timeout_seconds = float(initial_timeout_seconds)
        self.started_at = time.monotonic() if started_at is None else started_at
        self.deadline = self.started_at + self.initial_timeout_seconds
        self.renewal_count = 0
        self.wind_down_issued = False
        self._on_budget_change = on_budget_change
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

    # ── policy ───────────────────────────────────────────────────────────

    def evaluate(
        self,
        now: float,
        progress: Optional[TurnProgressSnapshot],
        *,
        wind_down_issued: Optional[bool] = None,
    ) -> DeadlineDecision:
        """Return the next wait step, whether to wind down, and whether time is up."""
        if wind_down_issued is not None:
            self.wind_down_issued = bool(wind_down_issued)
        stalled = False
        changed = False
        remaining = self.deadline - now
        if (
            self._renewable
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
        if remaining <= 0:
            return DeadlineDecision(
                wait_seconds=0.0,
                expired=True,
                wind_down=False,
                effective_deadline=self.deadline,
                renewal_count=self.renewal_count,
                stalled=stalled,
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
        )


class RetentionHost(Protocol):
    """The subagent-service operations the retention reaper needs."""

    _retain_tasks: Dict[str, "asyncio.Task[None]"]
    _closing: Set[str]

    def _track(self, coro: Awaitable[Any], name: str) -> "asyncio.Task[Any]": ...

    def _keyed(self, key: str) -> AbstractAsyncContextManager[None]: ...

    async def _close(self, record: Subagent, reason: str) -> bool: ...


def build_deadline_controller(
    turn: SubagentTurn, *, on_change: Optional[BudgetCallback] = None
) -> TurnDeadlineController:
    """Create the budget for one turn from the caller's requested limit."""
    return TurnDeadlineController(
        turn.initial_timeout_seconds or turn.timeout_seconds,
        on_budget_change=on_change,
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
