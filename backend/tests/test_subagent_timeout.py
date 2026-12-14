"""Activity-aware turn budget: renewal, stall detection and one-shot wind-down."""

from __future__ import annotations

import pytest

from claude_hub.services.subagent_timeout import (
    SUBAGENT_MAX_TOTAL_EXTENSION_SECONDS,
    SUBAGENT_NO_PROGRESS_STALL_SECONDS,
    SUBAGENT_PROGRESS_POLL_SECONDS,
    SUBAGENT_RENEWAL_MIN_BASE_SECONDS,
    SUBAGENT_TOOL_STALL_SECONDS,
    SUBAGENT_WINDDOWN_PROMPT,
    TurnDeadlineController,
    TurnProgressSnapshot,
)

BASE = 2700.0  # the documented default 45m


def _fresh(now: float, *, tools: int = 0, started: float | None = None) -> TurnProgressSnapshot:
    return TurnProgressSnapshot(
        last_activity_at=now,
        active_tool_calls=tools,
        latest_tool_started_at=started if started is not None else now,
    )


def test_budget_never_renews_after_a_short_bound() -> None:
    controller = TurnDeadlineController(SUBAGENT_RENEWAL_MIN_BASE_SECONDS - 1, started_at=0.0)
    decision = controller.evaluate(59.0, _fresh(59.0, tools=1))
    assert decision.renewal_count == 0
    assert decision.effective_deadline == pytest.approx(59.0)
    assert controller.wind_down_enabled is False
    expired = controller.evaluate(60.0, _fresh(60.0, tools=1))
    assert expired.expired is True
    assert controller.effective_timeout_seconds == pytest.approx(59.0)


def test_active_turn_renews_while_it_keeps_producing_output() -> None:
    controller = TurnDeadlineController(BASE, started_at=0.0)
    # Inside the check window, with fresh tool progress, the deadline moves.
    decision = controller.evaluate(2450.0, _fresh(2450.0, tools=1, started=2400.0))
    assert decision.expired is False
    assert decision.renewal_count == 1
    assert controller.effective_timeout_seconds > BASE
    assert controller.effective_timeout_seconds <= BASE + min(
        SUBAGENT_MAX_TOTAL_EXTENSION_SECONDS, BASE
    )


def test_renewal_is_capped_at_the_hard_ceiling() -> None:
    controller = TurnDeadlineController(BASE, started_at=0.0)
    now = 2400.0
    for _ in range(12):
        controller.evaluate(now, _fresh(now, tools=1, started=now - 30))
        now = controller.deadline - 1.0
    assert controller.effective_timeout_seconds == pytest.approx(
        BASE + min(SUBAGENT_MAX_TOTAL_EXTENSION_SECONDS, BASE)
    )
    # At the ceiling a further check cannot extend anything.
    decision = controller.evaluate(now, _fresh(now, tools=1, started=now - 30))
    assert decision.expired is False
    assert decision.effective_deadline == pytest.approx(
        BASE + min(SUBAGENT_MAX_TOTAL_EXTENSION_SECONDS, BASE)
    )


def test_silent_turn_does_not_renew_and_expires_at_its_budget() -> None:
    controller = TurnDeadlineController(BASE, started_at=0.0)
    # No progress for longer than the idle grace: no renewal.
    decision = controller.evaluate(2600.0, None)
    assert decision.renewal_count == 0
    assert decision.effective_deadline == pytest.approx(BASE)
    expired = controller.evaluate(BASE, None)
    assert expired.expired is True


def test_model_silence_pulls_the_deadline_in_and_winds_down_once() -> None:
    controller = TurnDeadlineController(BASE, started_at=0.0)
    progress = TurnProgressSnapshot(last_activity_at=100.0)
    # Six minutes of model silence, no tool running.
    early = controller.evaluate(600.0, progress)
    assert early.stalled is False
    stall_at = 100.0 + SUBAGENT_NO_PROGRESS_STALL_SECONDS + 1.0
    stalled = controller.evaluate(stall_at, progress)
    assert stalled.stalled is True
    assert stalled.expired is False
    assert stalled.wind_down is True
    assert controller.remaining(stall_at) == pytest.approx(120.0)
    # Latched: a second evaluation cannot ask twice.
    again = controller.evaluate(stall_at + 1.0, progress)
    assert again.wind_down is False
    assert again.expired is False


def test_hung_tool_call_uses_the_longer_tool_threshold() -> None:
    controller = TurnDeadlineController(BASE, started_at=0.0)
    progress = TurnProgressSnapshot(
        last_activity_at=10.0,
        active_tool_calls=1,
        latest_tool_started_at=20.0,
    )
    # A long test suite is credible below the tool threshold even with no output.
    early = controller.evaluate(20.0 + SUBAGENT_TOOL_STALL_SECONDS - 5.0, progress)
    assert early.stalled is False
    late = controller.evaluate(20.0 + SUBAGENT_TOOL_STALL_SECONDS + 1.0, progress)
    assert late.stalled is True


def test_an_open_approval_card_is_never_a_stall() -> None:
    controller = TurnDeadlineController(BASE, started_at=0.0)
    progress = TurnProgressSnapshot(last_activity_at=0.0, blocking_approvals=1)
    decision = controller.evaluate(2400.0, progress)
    assert decision.stalled is False
    assert decision.expired is False
    # A waiting card also proves the turn is alive, so it renews.
    assert controller.renewal_count >= 1


def test_wind_down_fires_only_inside_the_lead_window() -> None:
    # No renewal available: the final deadline is fixed, as on a real wall clock.
    controller = TurnDeadlineController(BASE, started_at=0.0, max_total_extension_seconds=0.0)
    early_now = BASE - 200.0
    before = controller.evaluate(early_now, TurnProgressSnapshot(last_activity_at=early_now - 30.0))
    assert before.wind_down is False
    near_now = BASE - 60.0
    near = controller.evaluate(near_now, TurnProgressSnapshot(last_activity_at=near_now - 300.0))
    assert near.wind_down is True
    assert "answer now with" in SUBAGENT_WINDDOWN_PROMPT
    assert "Do not start new file edits" in SUBAGENT_WINDDOWN_PROMPT


def test_wait_slice_is_bounded_so_the_loop_can_recheck() -> None:
    controller = TurnDeadlineController(BASE * 4, started_at=0.0)
    decision = controller.evaluate(1.0, _fresh(1.0))
    assert decision.wait_seconds == pytest.approx(SUBAGENT_PROGRESS_POLL_SECONDS)
    assert decision.wait_seconds < controller.remaining(1.0)


def test_budget_callback_reports_every_change() -> None:
    seen: list[tuple[float, int, bool]] = []
    controller = TurnDeadlineController(
        BASE,
        started_at=0.0,
        on_budget_change=lambda *args: seen.append(args),
        max_total_extension_seconds=0.0,
    )
    controller.evaluate(2450.0, _fresh(2450.0, tools=1, started=2400.0))
    assert seen == []
    near = BASE - 60.0
    controller.evaluate(near, _fresh(near, tools=1, started=near - 30.0))
    assert seen and seen[-1][2] is True


def test_a_broken_callback_cannot_break_the_wait() -> None:
    def boom(*_args: object) -> None:
        raise RuntimeError("callback failed")

    controller = TurnDeadlineController(BASE, started_at=0.0, on_budget_change=boom)
    decision = controller.evaluate(2450.0, _fresh(2450.0, tools=1, started=2400.0))
    assert decision.expired is False
