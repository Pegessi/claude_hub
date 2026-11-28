"""Zero-shadow-table obligation scan and push-driven task projection for Dot."""

from __future__ import annotations

from typing import Any, Optional

from claude_hub.services.dot.runtime.common import (
    _ATTENTION_REPORT_STATES,
    _QUESTION_REPORT_STATES,
    _TERMINAL_TASK_STATES,
    DotStore,
    _continue_report,
    _ended_at,
    _final_review_report,
    _first_line,
    _hub_report,
    _parse_time,
    _report_state,
    _report_summary_text,
    _reviewed_worker_return,
    _worker_report,
    _worker_return,
    now_iso,
)


def collect_pending_obligations(
    store: DotStore,
    wm: Any = None,
) -> dict[str, Any]:
    """Scan live WorkspaceManager tasks and active Focus items needing user action.

    Zero shadow tables: reads live ``workspace_manager.tasks`` and ``store.list_focus()``.
    """
    from claude_hub.models.schemas import TaskPhase, WorkspaceTaskRecipe
    from claude_hub.services import workspace_manager as default_wm

    manager = wm or default_wm
    awaiting_acceptance: list[dict[str, Any]] = []
    needs_input: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    live_tasks = list(getattr(manager, "tasks", {}).values())
    lifecycles = (
        manager.task_lifecycles(live_tasks)
        if live_tasks and hasattr(manager, "task_lifecycles")
        else {}
    )
    work_by_id = (
        {item.get("task_id"): item for item in store.list_work(include_closed=True)}
        if store.home.exists()
        else {}
    )

    for task in live_tasks:
        if getattr(task, "system_internal", False):
            continue
        status_val = getattr(
            getattr(task, "status", None), "value", str(getattr(task, "status", ""))
        )
        if status_val in ("done", "archived"):
            continue
        work_item = work_by_id.get(task.id)
        if work_item and work_item.get("stopped"):
            continue
        lifecycle = lifecycles.get(task.id)
        reason = getattr(lifecycle, "reason", "") if lifecycle else ""
        phase = getattr(lifecycle, "phase", None) if lifecycle else None
        is_failed_state = reason in ("failed", "liveness_attention") or status_val == "failed"
        if work_item and work_item.get("closed") and not is_failed_state:
            continue
        if is_failed_state and work_item and not work_item.get("review_due"):
            rev = work_item.get("review")
            if isinstance(rev, dict) and rev.get("verdict") in ("ok", "skip"):
                rev_at = _parse_time(rev.get("at"))
                fail_at = _parse_time(getattr(task, "failed_at", None)) or _parse_time(
                    getattr(task, "started_at", None)
                )
                if rev_at is not None and (fail_at is None or rev_at >= fail_at):
                    continue
        is_readonly = bool(getattr(task, "readonly", False)) or (
            getattr(task, "recipe", None) == WorkspaceTaskRecipe.TRIAGE_DIAGNOSE
        )
        entry = {
            "task_id": task.id,
            "workspace_id": getattr(task, "workspace_id", ""),
            "title": getattr(task, "title", task.id),
            "status": status_val,
            "reason": reason,
        }
        if reason in ("awaiting_acceptance", "review_skipped"):
            if not is_readonly:
                awaiting_acceptance.append(entry)
        elif (
            reason
            in (
                "worker_needs_input",
                "reviewer_needs_input",
                "review_failed_not_resumed",
            )
            or phase == TaskPhase.NEEDS_USER
        ):
            needs_input.append(entry)
        elif reason in ("failed", "liveness_attention") or status_val == "failed":
            failed.append(entry)

    focus_waiting_on_user: list[dict[str, Any]] = []
    if store.home.exists():
        for item in store.list_focus():
            if item.get("waiting_on") == "user" and int(item.get("remind_count") or 0) < 2:
                focus_waiting_on_user.append(
                    {
                        "id": item.get("id"),
                        "title": item.get("title"),
                        "priority": item.get("priority", 3),
                        "remind_count": int(item.get("remind_count") or 0),
                        "steps": item.get("steps") or [],
                    }
                )

    total = len(awaiting_acceptance) + len(needs_input) + len(failed) + len(focus_waiting_on_user)
    return {
        "total": total,
        "awaiting_acceptance": awaiting_acceptance,
        "needs_input": needs_input,
        "failed": failed,
        "focus_waiting_on_user": focus_waiting_on_user,
    }


def apply_morning_patrol_scan(
    store: DotStore,
    wm: Any = None,
    *,
    stamp: str,
    advance_reminders: bool = True,
    emit_event: bool | None = None,
) -> dict[str, Any]:
    """Scan live obligations and optionally advance Focus reminders + emit morning summary event."""
    result = collect_pending_obligations(store, wm)
    should_emit = advance_reminders if emit_event is None else emit_event
    if advance_reminders and result["focus_waiting_on_user"]:
        for item in result["focus_waiting_on_user"]:
            fid = item.get("id")
            if isinstance(fid, str) and fid:
                store.update_focus(
                    fid,
                    remind_count=int(item.get("remind_count") or 0) + 1,
                )
    if should_emit and result["total"] > 0 and store.home.exists():
        parts: list[str] = []
        if result["awaiting_acceptance"]:
            parts.append(f"{len(result['awaiting_acceptance'])} awaiting acceptance")
        if result["needs_input"]:
            parts.append(f"{len(result['needs_input'])} needing user input")
        if result["failed"]:
            parts.append(f"{len(result['failed'])} failed/stalled")
        if result["focus_waiting_on_user"]:
            parts.append(f"{len(result['focus_waiting_on_user'])} Focus item(s) waiting on user")
        summary = "Pending obligations: " + ", ".join(parts)
        store.add_inbox(
            "system.morning_patrol",
            summary,
            key=f"system.morning_patrol:{stamp}",
            topic="system.morning_patrol",
        )
    return result


def watch_own_created_task(service: Any, task: Any) -> bool:
    """Auto-watch non-terminal tasks created directly from Dot's Chat tab."""
    if not service.is_set_up():
        return False
    tab_id = service.tab_id()
    if not tab_id:
        return False
    source = getattr(task, "source", None)
    status = getattr(getattr(task, "status", None), "value", str(getattr(task, "status", "")))
    if (
        getattr(source, "kind", None) != "chat"
        or getattr(source, "tab_id", None) != tab_id
        or status in _TERMINAL_TASK_STATES
    ):
        return False
    if service.store.get_work(task.id) is not None:
        return False
    service.store.ensure()
    reports = service._reports(getattr(task, "workspace_id", ""), task.id)
    report = reports[-1] if reports else None
    result = next((old for old in reversed(reports) if _worker_report(old)), None)
    agent_type = getattr(
        getattr(task, "agent_type", None), "value", str(getattr(task, "agent_type", ""))
    )
    service.store.upsert_work(
        task.id,
        workspace_id=getattr(task, "workspace_id", ""),
        title=getattr(task, "title", task.id),
        agent_type=agent_type,
        status=status,
        watched=True,
        watched_at=now_iso(),
        closed=False,
        stopped=False,
        last_report_id=getattr(report, "id", None),
        announced_report_id=getattr(result, "id", None),
        announced_status=status,
        announced_review_cycle=(
            getattr(task, "review_cycle", 0)
            if _final_review_report(task, reports) is not None
            else 0
        ),
    )
    return True


def project_committed_task_transition(service: Any, task: Any) -> int:
    """Project a committed Workspace task/report mutation into Dot's HubEventStream."""
    if not service.is_set_up() or task is None:
        return 0
    watch_own_created_task(service, task)
    task_id = str(getattr(task, "id", "") or "")
    if not task_id:
        return 0
    item = service.store.get_work(task_id)
    if item is None or item.get("stopped"):
        return 0
    status = getattr(getattr(task, "status", None), "value", str(getattr(task, "status", "")))
    ended = _ended_at(task)
    rerun = (
        ended is not None
        and status == item.get("status")
        and "ended_at" in item
        and ended != item["ended_at"]
    )
    if item.get("closed"):
        if ended and "ended_at" not in item:
            service.store.upsert_work(task_id, ended_at=ended)
        if status == item.get("status") and not rerun:
            return 0

    previous = item.get("status")
    reports = service._reports(
        str(item.get("workspace_id") or getattr(task, "workspace_id", "")), task_id
    )
    report = reports[-1] if reports else None
    report_id = getattr(report, "id", None)
    seen_ids = [getattr(old, "id", None) for old in reports]
    last_seen = item.get("last_report_id")
    new_reports = reports[seen_ids.index(last_seen) + 1 :] if last_seen in seen_ids else reports
    fresh = [new for new in new_reports if not _hub_report(new)]
    latest = fresh[-1] if fresh else None
    returned = [new for new in fresh if _worker_report(new)]
    changes: dict[str, Any] = {}
    notices: list[tuple[str, str, Optional[str]]] = []
    if status != previous:
        changes["status"] = status
    if not item.get("first_verdict") and any(
        _report_state(new) in _QUESTION_REPORT_STATES for new in fresh
    ):
        changes["asked"] = True
    review_due = None if item.get("watched") else True
    new_returns = [new for new in returned if _worker_return(new)]
    new_result = bool(new_returns)
    again = status == previous and new_result
    title = item.get("title") or getattr(task, "title", None) or task_id
    result = new_returns[-1] if new_returns else None
    for old in [] if new_returns else reversed(reports):
        if _continue_report(old, task):
            break
        if _worker_report(old):
            result = old
            break
    result_id = getattr(result, "id", None)
    announced = item.get("announced_report_id")
    at = seen_ids.index(announced) if announced in seen_ids else None
    since = reports[at + 1 :] if at is not None else None
    announced_return = at is not None and _worker_return(reports[at])
    same_result = (
        bool(announced)
        and since is not None
        and not any(_worker_return(old) for old in since)
        and (
            any(_report_state(new).startswith("review_") for new in fresh)
            if status == "review"
            else (
                item.get("announced_status") in ("review", "done")
                or (item.get("announced_status") != "failed" and announced_return)
                if status == "done"
                else ended is not None and ended == item.get("ended_at")
            )
        )
    )
    failure = str(getattr(task, "failure_reason", None) or "") if status == "failed" else ""
    final_review = _final_review_report(task, reports)
    review_gate_pending = status == "review" and (
        (
            getattr(task, "review_requested_at", None) is not None
            and getattr(task, "review_completed_at", None) is None
        )
        or (
            getattr(getattr(task, "task_mode", None), "value", None) in {"reviewed", "autonomous"}
            and getattr(task, "human_acceptance_requested_at", None) is None
            and getattr(task, "review_skipped_at", None) is None
        )
    )
    if (
        status in ("review", "failed")
        and final_review is None
        and not review_gate_pending
        and (status != previous or again or rerun)
        and not same_result
    ):
        card = service._result_card(item, status, result, failure)
        changes.update(result_card=card.id, review_due=review_due)
        changes.update(announced_report_id=result_id, announced_status=status)
        said = _report_summary_text(result)
        if failure and _report_state(result) != "failed":
            said = failure
        summary = _first_line(said, 300)
        kind = "task_ready" if status == "review" else "task_failed"
        notices.append((kind, f"{title} — {summary or status}", card.id))
    elif (
        status == "done"
        and (previous not in ("review", "done") or rerun or new_result)
        and not same_result
    ):
        card = service._result_card(item, status, result)
        changes.update(result_card=card.id, review_due=review_due)
        changes.update(announced_report_id=result_id, announced_status=status)
        notices.append(("task_done", f"{title} — done", card.id))
    review_cycle = getattr(task, "review_cycle", 1)
    if final_review is not None and item.get("announced_review_cycle") != review_cycle:
        worker_result = _reviewed_worker_return(task, reports)
        if worker_result is not None and worker_result.id != item.get("announced_report_id"):
            changes.update(
                announced_report_id=worker_result.id,
                announced_status=status,
                review_due=review_due,
            )
        event_key = f"task_review_passed:{task_id}:{review_cycle}"
        existing = next(
            (
                event
                for event in service.store.list_inbox(unread_only=False)
                if event.get("key") == event_key
            ),
            None,
        )
        if existing is not None:
            changes["result_card"] = existing.get("card_id")
        else:
            card = service._result_card(item, status, worker_result, final_review=final_review)
            changes["result_card"] = card.id
            notices.append(
                (
                    "task_review_passed",
                    "Final independent review passed; awaiting human acceptance. "
                    f"{_first_line(title, 80)} — {_first_line(_report_summary_text(final_review, final_review.message), 200)}",
                    card.id,
                )
            )
        changes["announced_review_cycle"] = review_cycle
    asking = latest if _report_state(latest) in _ATTENTION_REPORT_STATES else None
    if asking is None and status == "review":
        step = next(
            (
                new
                for new in reversed(fresh)
                if _report_state(new).startswith("review_") or _worker_return(new)
            ),
            None,
        )
        asking = step if _report_state(step) == "review_needs_input" else None
    if final_review is not None:
        asking = None
    if (
        asking is not None
        and status not in _TERMINAL_TASK_STATES
        and (not notices or _report_state(asking) == "review_needs_input")
        and getattr(asking, "id", None) != item.get("announced_question_report_id")
    ):
        question = _first_line(_report_summary_text(asking), 300)
        notices.append(("task_needs_input", f"{title} — {question}", None))
        if getattr(asking, "id", None):
            changes["announced_question_report_id"] = getattr(asking, "id", None)
    if report_id and report_id != last_seen and not review_gate_pending:
        changes["last_report_id"] = report_id
    if status in _TERMINAL_TASK_STATES:
        changes["closed"] = True
        if ended and ended != item.get("ended_at"):
            changes["ended_at"] = ended
    elif item.get("closed"):
        changes["closed"] = False
    key = ":".join(str(part or "") for part in (task_id, status, report_id, ended))
    for kind, text, card_id in notices:
        extra_event = {"card_id": card_id} if card_id else {}
        event_key = (
            f"task_review_passed:{task_id}:{review_cycle}"
            if kind == "task_review_passed"
            else f"{kind}:{key}"
        )
        service.store.add_inbox(kind, text, task_id=task_id, key=event_key, **extra_event)
    if changes:
        service.store.upsert_work(task_id, **changes)
    if notices:
        service._wake_pending = True
    return len(notices)
