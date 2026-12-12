"""Blind-Review-First and strict cross-review execution mixin for GoalRunController."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

from ...models.chat_image import ChatImageAttachment
from ...models.goal_run import (
    GOAL_STRICT_REVIEW_HARD_MAX_ROUNDS,
    GOAL_STRICT_REVIEW_HISTORY_LIMIT,
    GOAL_STRICT_REVIEW_MAX_ROUNDS,
    GoalBlockedReason,
    GoalDispatchState,
    GoalRun,
    GoalRunStatus,
    GoalStrictReviewRound,
    utc_now,
)
from .store import GoalRunStore
from .strict_review import (
    StrictReviewerCallback,
    StrictReviewOutcome,
    block_unverifiable_push,
    evaluate_review_continuation,
    format_strict_review_feedback,
)
from .strict_review import invalidate_push_authorization as _invalidate_push_authorization
from .strict_review import (
    run_subagent_strict_review,
)

if TYPE_CHECKING:
    from .controller import DispatchCallback


def _is_blind_review_first(goal: GoalRun) -> bool:
    return bool(
        goal.strict_review
        and goal.strict_review_preset == "cross_review_slim"
        and not goal.plan_first
    )


def _should_start_blind_initial_review(goal: GoalRun) -> bool:
    return (
        _is_blind_review_first(goal)
        and goal.execution_owner != "provider_native"
        and goal.status == GoalRunStatus.ACTIVE
        and not goal.strict_review_in_progress
        and goal.dispatch_state == GoalDispatchState.IDLE
        and not goal.resume_after_turn
        and goal.strict_review_rounds == 0
        and goal.turns_completed == 0
        and goal.pending_input is None
        and not goal.strict_review_push_pending
    )


class GoalStrictReviewExecutionMixin:
    store: GoalRunStore
    dispatch: DispatchCallback | None
    strict_reviewer: StrictReviewerCallback | None
    _strict_review_tasks: dict[str, asyncio.Task[Any]]
    _strict_review_runners: dict[str, asyncio.Task[GoalRun]]
    _review_steer_images: dict[str, list[ChatImageAttachment]]

    def _lock_for(self, goal_id: str) -> asyncio.Lock:
        raise NotImplementedError

    def _prepare_dispatch_locked(self, goal_id: str) -> GoalRun:
        raise NotImplementedError

    async def _dispatch_prepared(self, goal: GoalRun) -> GoalRun:
        raise NotImplementedError

    def _notify_tab_ready(self, tab_id: str) -> None:
        raise NotImplementedError

    async def _inspect_push_candidate(
        self, goal: GoalRun, assistant_text: str
    ) -> tuple[str | None, str | None]:
        raise NotImplementedError

    def _prepare_blind_review_locked(self, goal_id: str) -> GoalRun:
        goal = self.store.get(goal_id)
        effective_limit = min(
            GOAL_STRICT_REVIEW_HARD_MAX_ROUNDS,
            max(goal.strict_review_max_rounds, GOAL_STRICT_REVIEW_MAX_ROUNDS),
        )
        goal.strict_review_in_progress = True
        goal.current_turn_id = None
        goal.pending_step_id = None
        goal.dispatch_state = GoalDispatchState.DISPATCHED
        goal.dispatched_objective_revision = goal.objective_revision
        goal.status_message = f"Running blind cross-model review (round 1/{effective_limit})…"
        return self.store.put(goal)

    def _spawn_background_strict_review(
        self,
        goal_id: str,
        *,
        worker_turn_id: str = "blind-r1",
        assistant_text: str = "",
    ) -> asyncio.Task[GoalRun]:
        existing = self._strict_review_runners.get(goal_id)
        if existing is not None and not existing.done():
            return existing
        runner: asyncio.Task[GoalRun] = asyncio.create_task(
            self._execute_strict_review(
                goal_id,
                worker_turn_id=worker_turn_id,
                assistant_text=assistant_text,
            )
        )
        self._strict_review_runners[goal_id] = runner

        def _cleanup(done_task: asyncio.Task[GoalRun]) -> None:
            if self._strict_review_runners.get(goal_id) is done_task:
                self._strict_review_runners.pop(goal_id, None)
            if not done_task.cancelled():
                with contextlib.suppress(BaseException):
                    done_task.exception()

        runner.add_done_callback(_cleanup)
        return runner

    async def wait_for_strict_review(self, goal_id: str) -> GoalRun:
        """Await any in-flight background strict review runner for ``goal_id``."""
        while True:
            runner = self._strict_review_runners.get(goal_id)
            if runner is None or runner.done():
                break
            await asyncio.shield(runner)
        return self.store.get(goal_id)

    async def _cancel_strict_review(self, goal_id: str) -> None:
        current_task = asyncio.current_task()
        task = self._strict_review_tasks.pop(goal_id, None)
        runner = self._strict_review_runners.pop(goal_id, None)
        to_await: list[asyncio.Task[Any]] = []
        if task is not None and not task.done() and task is not current_task:
            task.cancel()
            to_await.append(task)
        if runner is not None and not runner.done() and runner is not current_task:
            if task is None:
                runner.cancel()
            to_await.append(runner)
        if to_await:
            await asyncio.gather(*to_await, return_exceptions=True)

    async def _execute_strict_review(
        self,
        goal_id: str,
        *,
        worker_turn_id: str,
        assistant_text: str,
    ) -> GoalRun:
        current = self.store.get(goal_id)
        if not current.strict_review_in_progress or current.status != GoalRunStatus.ACTIVE:
            return current
        round_number = current.strict_review_rounds + 1
        reviewed_objective_revision = current.dispatched_objective_revision
        reviewed_cycle = current.strict_review_cycle
        reviewer_cb = self.strict_reviewer or run_subagent_strict_review

        async def _invoke_reviewer() -> Any:
            pre_target = None
            if current.strict_review_push_branch:
                pre_target, _ = await self._inspect_push_candidate(current, assistant_text)
            return pre_target, await reviewer_cb(current, assistant_text, round_number)

        task: asyncio.Task[Any] = asyncio.create_task(_invoke_reviewer())
        self._strict_review_tasks[goal_id] = task
        review_error = False
        try:
            pre_target, outcome = await task
        except asyncio.CancelledError:
            async with self._lock_for(goal_id):
                latest = self.store.get(goal_id)
                if latest.strict_review_in_progress:
                    latest.strict_review_in_progress = False
                    latest.strict_review_subagent_id = None
                    if (
                        latest.dispatch_state == GoalDispatchState.DISPATCHED
                        and latest.current_turn_id is None
                    ):
                        latest.dispatch_state = GoalDispatchState.IDLE
                    latest = self.store.put(latest)
            if (
                not latest.strict_review_in_progress
                and latest.dispatch_state == GoalDispatchState.IDLE
            ):
                self._notify_tab_ready(latest.tab_id)
            caller = asyncio.current_task()
            if caller is not None and caller.cancelling() > 0:
                raise
            return latest
        except Exception as exc:
            # An error is failed verification, never a PASS. Keep an auditable
            # round and let queued user input reach the worker with this evidence.
            outcome = StrictReviewOutcome(
                verdict="BLOCK",
                summary=f"Strict cross-review could not complete: {exc}"[:2000],
                findings=[],
                reviewer_provider="unavailable",
            )
            review_error = True
        finally:
            if self._strict_review_tasks.get(goal_id) is task:
                self._strict_review_tasks.pop(goal_id, None)

        prepared: GoalRun | None = None
        rearmed: GoalRun | None = None
        async with self._lock_for(goal_id):
            latest = self.store.get(goal_id)
            if not latest.strict_review_in_progress or latest.status != GoalRunStatus.ACTIVE:
                return latest
            post_target: str | None = None
            skip_reason: str | None = None
            if latest.strict_review_push_branch and outcome.verdict == "PASS":
                post_target, skip_reason = await self._inspect_push_candidate(
                    latest, assistant_text
                )
            stale_review = (
                latest.objective_revision != reviewed_objective_revision
                or latest.dispatched_objective_revision != latest.objective_revision
                or latest.strict_review_cycle != reviewed_cycle
            )
            changed_target = (
                latest.strict_review_push_branch
                and outcome.verdict == "PASS"
                and pre_target != post_target
            )
            retry_changed_target = changed_target and latest.pending_input is None
            settled: GoalRun | None = None
            rearmed = None
            if retry_changed_target and not stale_review:
                latest.strict_review_push_attempts += 1
                if latest.strict_review_push_attempts >= GOAL_STRICT_REVIEW_HARD_MAX_ROUNDS:
                    latest.strict_review_subagent_id = None
                    settled = self.store.put(
                        block_unverifiable_push(latest, "checkout changed during review")
                    )
            if settled is not None:
                pass
            elif retry_changed_target or stale_review:
                # Objective or cycle changed while reviewer ran: do not charge the new
                # cycle's round counter or pollute its history with a stale verdict.
                latest.strict_review_in_progress = False
                latest.strict_review_subagent_id = None
                latest.strict_review_feedback = None
                latest.dispatch_state = GoalDispatchState.IDLE
                self.store.put(latest)
                if _should_start_blind_initial_review(latest):
                    rearmed = self._prepare_blind_review_locked(latest.id)
                else:
                    rearmed = None
                    prepared = self._prepare_dispatch_locked(latest.id)
            else:
                rearmed = None
                latest.strict_review_in_progress = False
                latest.strict_review_rounds = round_number
                latest.strict_review_subagent_id = outcome.reviewer_subagent_id
                round_record = GoalStrictReviewRound(
                    cycle=latest.strict_review_cycle,
                    round_number=round_number,
                    worker_turn_id=worker_turn_id,
                    reviewer_subagent_id=outcome.reviewer_subagent_id,
                    reviewer_tab_id=outcome.reviewer_tab_id,
                    reviewer_provider=outcome.reviewer_provider,
                    reviewer_model=outcome.reviewer_model,
                    reviewed_scope=outcome.reviewed_scope,
                    reviewed_head_sha=outcome.reviewed_head_sha,
                    verdict="PASS" if outcome.verdict == "PASS" else "BLOCK",
                    summary=outcome.summary,
                    findings=outcome.findings,
                )
                latest.strict_review_history.append(round_record)
                latest.strict_review_history = latest.strict_review_history[
                    -GOAL_STRICT_REVIEW_HISTORY_LIMIT:
                ]
                latest.dispatch_state = GoalDispatchState.IDLE
                if latest.pending_input is not None:
                    latest.strict_review_feedback = format_strict_review_feedback(round_record)
                    latest.status_message = (
                        "Strict cross-review finished; addressing queued user input"
                    )
                    # A queued human steer takes precedence over automatic PASS
                    # completion or BLOCK parking, including the last review round.
                    # Start a fresh budget only when this cycle has exhausted it.
                    if round_number >= latest.strict_review_max_rounds:
                        latest.strict_review_cycle += 1
                        latest.strict_review_rounds = 0
                        latest.strict_review_max_rounds = GOAL_STRICT_REVIEW_MAX_ROUNDS
                    self.store.put(latest)
                    prepared = self._prepare_dispatch_locked(latest.id)
                elif review_error:
                    latest.status = GoalRunStatus.BLOCKED
                    latest.blocked_reason = GoalBlockedReason.STRICT_REVIEW
                    latest.status_message = round_record.summary
                    settled = self.store.put(latest)
                elif (
                    round_record.verdict == "PASS"
                    and latest.strict_review_push_branch
                    and not skip_reason
                ):
                    if latest.strict_review_push_attempts >= GOAL_STRICT_REVIEW_HARD_MAX_ROUNDS:
                        settled = self.store.put(
                            block_unverifiable_push(latest, "automatic push retry limit reached")
                        )
                    else:
                        latest.strict_review_push_attempts += 1
                        latest.strict_review_feedback = None
                        latest.strict_review_push_pending = True
                        latest.strict_review_push_target = post_target
                        latest.status_message = "Review passed; preparing the feature branch push"
                        if self.dispatch is None:
                            _invalidate_push_authorization(latest)
                            latest.status = GoalRunStatus.PAUSED
                            latest.status_message = (
                                "Review passed; automatic push continuation is not connected"
                            )
                            settled = self.store.put(latest)
                        else:
                            self.store.put(latest)
                            prepared = self._prepare_dispatch_locked(latest.id)
                elif round_record.verdict == "PASS":
                    self._review_steer_images.pop(goal_id, None)
                    latest.pending_image_count = 0
                    latest.pending_image_fingerprint = ""
                    latest.strict_review_feedback = None
                    latest.status = GoalRunStatus.COMPLETE
                    latest.completed_at = utc_now()
                    reviewer_label = (
                        f"{round_record.reviewer_provider}/{round_record.reviewer_model}"
                        if round_record.reviewer_model
                        else round_record.reviewer_provider
                    )
                    advisory_count = sum(
                        1 for f in round_record.findings if f.severity not in {"P0", "P1"}
                    )
                    advisory_note = (
                        f", {advisory_count} P2/P3 suggestion{'s' if advisory_count != 1 else ''}"
                        if advisory_count
                        else ""
                    )
                    latest.status_message = (
                        f"Passed strict cross-review (round {round_number}, "
                        f"{reviewer_label}{advisory_note}): {round_record.summary[:240]}"
                    )
                    if skip_reason:
                        latest.status_message += f"; automatic push skipped: {skip_reason}"
                    settled = self.store.put(latest)
                else:
                    active_cycle_history = [
                        item
                        for item in latest.strict_review_history
                        if item.cycle == latest.strict_review_cycle
                    ]
                    decision = evaluate_review_continuation(
                        active_cycle_history,
                        base_max_rounds=latest.strict_review_max_rounds,
                        hard_max_rounds=GOAL_STRICT_REVIEW_HARD_MAX_ROUNDS,
                    )
                    latest.strict_review_feedback = format_strict_review_feedback(round_record)
                    if not decision.should_continue:
                        latest.status = GoalRunStatus.BLOCKED
                        latest.blocked_reason = GoalBlockedReason.STRICT_REVIEW
                        if decision.reason == "impasse":
                            latest.status_message = (
                                f"Strict cross-review stopped early on round {round_number}/"
                                f"{latest.strict_review_max_rounds} due to a recurring blocker "
                                f"impasse ({round_record.reviewer_provider}): "
                                f"{round_record.summary[:200]} — steer the Goal or complete manually"
                            )
                        else:
                            latest.status_message = (
                                f"Strict cross-review blocked after {round_number}/"
                                f"{latest.strict_review_max_rounds} rounds: "
                                f"{round_record.summary[:240]}"
                            )
                        settled = self.store.put(latest)
                    else:
                        if decision.reason == "converging_grace":
                            latest.strict_review_max_rounds = decision.effective_max_rounds
                            latest.status_message = (
                                f"Cross-review round {round_number} blockers are converging; "
                                f"granted grace round {round_number + 1}/"
                                f"{latest.strict_review_max_rounds} "
                                f"({round_record.reviewer_provider})…"
                            )
                        else:
                            latest.status_message = (
                                f"Cross-review round {round_number} requested fixes "
                                f"({round_record.reviewer_provider}); continuing…"
                            )
                        if self.dispatch is None:
                            latest.status = GoalRunStatus.PAUSED
                            latest.status_message = "automatic continuation is not connected"
                            settled = self.store.put(latest)
                        else:
                            self.store.put(latest)
                            prepared = self._prepare_dispatch_locked(latest.id)
        if settled is not None:
            if (
                not settled.strict_review_in_progress
                and settled.dispatch_state == GoalDispatchState.IDLE
            ):
                self._notify_tab_ready(settled.tab_id)
            return settled
        if rearmed is not None and rearmed.strict_review_in_progress:
            return await self._execute_strict_review(
                goal_id,
                worker_turn_id="blind-r1",
                assistant_text="",
            )
        if prepared is not None and prepared.dispatch_state == GoalDispatchState.PENDING:
            return await self._dispatch_prepared(prepared)
        final_goal = self.store.get(goal_id)
        if (
            not final_goal.strict_review_in_progress
            and final_goal.dispatch_state == GoalDispatchState.IDLE
        ):
            self._notify_tab_ready(final_goal.tab_id)
        return final_goal
