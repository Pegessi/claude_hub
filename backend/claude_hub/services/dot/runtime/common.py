"""Dot service: tab ownership, per-turn context, journal sync, delegation and wake-ups."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from claude_hub.services import workspace_state_policy as state_policy

from ..context import TurnPack, build_session_pack, build_turn_pack, reach_note
from ..index import DotIndex
from ..lessons import lesson_score, lint_brief, same_rule, session_rules
from ..prompts import (
    BRIEF_TEMPLATE,
    QUIET_REPLY,
    RETIRED_WAKE_MESSAGES,
    TIDY_MESSAGE,
    WAKE_MESSAGE,
    format_task_brief,
)
from ..storage.cards import FOCUS_LIMIT, Card, now_iso, utc_now
from ..storage.store import DotStore

logger = logging.getLogger(__name__)

TAB_STREAM_WORKSPACE_ID = "terminal-tabs"
TAB_STREAM_SESSION_PREFIX = "terminal-tab-"
# Rotate the provider session before raw history piles up.
MAX_SESSION_TURNS = 24
MAX_SESSION_AGE = timedelta(hours=18)
# Dot is woken only by watcher events (run now). Schedules need a timing, so the
# wake-up gets one that never comes due: ten years.
WAKE_INTERVAL_SECONDS = 10 * 365 * 24 * 3600
TIDY_CRON = "17 3 * * *"
# Task state changes are rare; one cheap in-memory pass a minute is enough.
WATCH_INTERVAL_SECONDS = 60.0
# A wake-up that gave way to the user (or failed) waits this long before it runs again.
YIELD_PAUSE_SECONDS = 180.0
# A wake-up that ran again (stopped, failed) may send the same notice twice: skip it.
NOTIFY_REPEAT_SECONDS = 1800.0
# Long tasks should surface silence early; a brief can still raise it per task.
DEFAULT_STALL_HOURS = 1.0
_TERMINAL_TASK_STATES = {"done", "failed"}
# Only running tasks can look stuck; review waits on a person, todo was never started.
# A worker question: it counts against first pass.
_QUESTION_REPORT_STATES = {"needs_input", "blocked"}
_ATTENTION_REPORT_STATES = _QUESTION_REPORT_STATES | {"review_needs_input"}
# Report states that hand the work back (a new round after a verdict).
_RETURN_REPORT_STATES = {"ready_for_review", "completed", "failed"}
# review_reason of the report the Hub writes when a task is moved to review by hand,
_MANUAL_REVIEW_REASON = "Manual status transition to REVIEW."
# ... and the end of the review_reason of the Hub's stuck-review reaper.
_REAPER_REASON_SUFFIX = "recovered by background dispatcher."
# Per report field on a result card; a huge report must not make the card unsavable.
RESULT_TEXT_LIMIT = 20_000
# Prepared turns waiting for their end; more than this and the oldest never ended.
_SENT_TURNS_KEPT = 10
_JOURNAL_TEXT_LIMIT = 20_000
# skip: Dot cannot judge this one (say why in the note). Not counted anywhere.
REVIEW_VERDICTS = ("ok", "redo", "skip")
# change: the user changed what they want. No lesson, and not counted in the first-pass rate.
REVIEW_CAUSES = ("brief", "env", "worker", "change")
# First-pass rate covers the latest reviews only, so it shows the current trend.
STATS_WINDOW = 20


class LessonNotFound(LookupError):
    """A review named a lesson id that does not exist."""


class DelegateNotStarted(Exception):
    """The delegated task was created (and is tracked) but did not start."""


@dataclass
class TurnPlan:
    """What the provider transport must apply before sending one Dot turn."""

    rotate: bool
    new_session: bool
    prepared_generation: str
    system_pack: str
    turn_pack: str
    # The acknowledgement identifies this preparation, even if another turn sees the same events.
    delivery_id: str | None
    delivered_event_ids: list[str]


def _parse_time(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _checklist(value: Any) -> list[str]:
    """Done-when items; work items from before checklists hold one string."""
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    return []


def _ended_at(task: Any) -> Optional[str]:
    """When the task's latest run failed or finished; each run sets its own stamp."""
    status = getattr(getattr(task, "status", None), "value", None)
    field = {"failed": "failed_at", "done": "completed_at"}.get(str(status))
    moment = getattr(task, field, None) if field else None
    return moment.isoformat() if isinstance(moment, datetime) else None


def _report_state(report: Any) -> str:
    return str(getattr(getattr(report, "state", None), "value", "") or "")


def _sent_turns(state: dict[str, Any]) -> list[dict[str, Any]]:
    turns = state.get("sent_turns")
    return [turn for turn in turns if isinstance(turn, dict)] if isinstance(turns, list) else []


def _worker_report(report: Any) -> bool:
    """A report from the worker itself: not a Hub review request, not the Hub reviewer,
    not a Hub audit line (lessons put into a prompt)."""
    return (
        not _hub_report(report)
        and not _report_state(report).startswith("review_")
        and getattr(report, "risk_level", None) != "system_audit"
    )


def _worker_return(report: Any) -> bool:
    """A worker report that hands work back: a result (or failure) for a person."""
    return _worker_report(report) and _report_state(report) in _RETURN_REPORT_STATES


def _reviewed_worker_return(task: Any, reports: list[Any]) -> Any:
    """Return the worker result reviewed in the current ``task.review_cycle``."""
    requested_at = _parse_time(getattr(task, "review_requested_at", None))
    cycle = getattr(task, "review_cycle", 0)
    return next(
        (
            old
            for old in reversed(reports)
            if _worker_return(old)
            and getattr(old, "review_cycle", 0) == cycle
            and (returned_at := _parse_time(getattr(old, "created_at", None))) is not None
            and requested_at is not None
            and returned_at <= requested_at
        ),
        None,
    )


def _continue_report(report: Any, task: Any) -> bool:
    """The report the Hub writes when a person continues the task (their message, or
    "Task continued ..."). It is written as the run starts, with the same time.
    """
    started = getattr(task, "started_at", None)
    return (
        _report_state(report) == "working"
        and getattr(report, "risk_level", None) != "system_audit"
        and started is not None
        and getattr(report, "created_at", None) == started
    )


def _hub_report(report: Any) -> bool:
    """A report the Hub wrote to ask for a review: a manual move to review, a review
    asked again, or the stuck-review reaper. It carries no work and no question, so
    it is neither a new round, a result to show, nor news for Dot.
    """
    decision = getattr(getattr(report, "review_decision", None), "value", None)
    reason = str(getattr(report, "review_reason", None) or "")
    return (
        decision == "request"
        and not getattr(report, "changed_files", None)
        and not getattr(report, "validation", None)
        and not getattr(report, "risks", None)
        and (
            reason == getattr(report, "message", None)
            or reason == _MANUAL_REVIEW_REASON
            or reason.endswith(_REAPER_REASON_SUFFIX)
        )
    )


def _clip_text(text: str, limit: int = RESULT_TEXT_LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _first_line(text: str, limit: int = 200) -> str:
    for line in text.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line if len(line) <= limit else line[: limit - 1] + "…"
    return ""


def _report_summary_text(report: Any, fallback: str = "") -> str:
    if report is None:
        return fallback
    zh = _first_line(str(getattr(report, "summary_zh", None) or ""), 240)
    en = _first_line(str(getattr(report, "message", None) or ""), 240)
    if zh and en and zh != en:
        return f"{zh} ({en})"
    return zh or en or fallback


def _build_delegate_receipt(
    *,
    goal: str,
    checks: list[str],
    agent_type: str,
    model: Optional[str] = None,
    session_kind: Any = None,
    use_ephemeral: Optional[bool] = None,
    auto_worktree: bool = True,
    readonly: bool = False,
    why: str = "",
) -> str:
    """Build a concise 3-line human-readable contract receipt (What & step; Who & boundary; When notified)."""
    goal_line = _first_line(goal, 200) or goal.strip()[:200]
    acceptance = " | ".join(
        f"{index}) {_first_line(check, 140)}" for index, check in enumerate(checks, 1)
    )
    model_label = f"{agent_type}:{model.strip()}" if model else agent_type
    if readonly:
        isolation = "readonly investigation (no edits, no worktree)"
    elif auto_worktree:
        isolation = "isolated git worktree (auto-push off)"
    else:
        isolation = "workspace path (no worktree)"
    why_label = f" · why: {why}" if why else ""
    return "\n".join(
        [
            f"① What & step: {goal_line} — Done when: {acceptance}",
            f"② Who & boundary: {model_label} · {isolation}{why_label}",
            f"③ Notify: only when it finishes or is truly stuck; routine progress stays quiet.",
        ]
    )


def _final_review_report(task: Any, reports: list[Any]) -> Any:
    """Return the applied final verdict, not a later reviewer echo or plan approval."""
    completed = _parse_time(getattr(task, "review_completed_at", None))
    requested = _parse_time(getattr(task, "review_requested_at", None))
    cycle = getattr(task, "review_cycle", 1)
    if (
        task.status.value != "review"
        or not getattr(task, "human_acceptance_requested_at", None)
        or getattr(task, "human_accepted_at", None)
        or completed is None
        or requested is None
        or not state_policy.current_round_has_verdict(cycle, getattr(task, "reviewed_cycle", 0))
    ):
        return None
    for report in reversed(reports):
        at = _parse_time(getattr(report, "created_at", None))
        if (
            getattr(report, "review_cycle", 0) == cycle
            and getattr(report, "session_id", None) == getattr(task, "review_session_id", None)
            and at is not None
            and requested <= at <= completed
            and _report_state(report) in {"review_passed", "review_failed", "review_needs_input"}
        ):
            return report if _report_state(report) == "review_passed" else None
    return None


def _auto_accepted_review_report(task: Any, reports: list[Any]) -> Any:
    """Return the current-cycle review_passed report for an auto-accepted DONE task."""
    if (
        getattr(getattr(task, "status", None), "value", None) != "done"
        or getattr(task, "closed_reason", None) != "auto_accepted_on_review_pass"
    ):
        return None
    cycle = getattr(task, "review_cycle", 1)
    for report in reversed(reports):
        if (
            getattr(report, "review_cycle", 0) in {cycle, 0}
            and _report_state(report) == "review_passed"
        ):
            return report
    return None
