"""Zero-shadow-table obligation scan, unified attention graph, and task projection for Dot."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from claude_hub.services.agent_stream.redaction import mask_secrets
from claude_hub.services.dot.runtime.common import (
    _ATTENTION_REPORT_STATES,
    _QUESTION_REPORT_STATES,
    _TERMINAL_TASK_STATES,
    DotStore,
    _auto_accepted_review_report,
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
from claude_hub.services.dot.storage.memory import ACTION_REMIND_PARK_THRESHOLD

DEFAULT_ATTENTION_HOT_HOURS = 48.0
_MAX_ATTENTION_PROJECTS = 8
_MAX_ATTENTION_CHATS_PER_PROJECT = 5
_MAX_ATTENTION_TOTAL_CHATS = 15
_INTERNAL_TAB_NAME_PREFIXES = (
    "feedback reaper:",
    "dot scouting:",
    "[dot tidy]",
    "dot background tidy",
)


def _as_utc(value: Any) -> Optional[datetime]:
    parsed = _parse_time(value)
    if parsed is None:
        return None
    return parsed.astimezone(timezone.utc)


def _local_moment(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now().astimezone()
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc).astimezone()
    return now.astimezone()


def local_patrol_stamp(now: Optional[datetime] = None) -> str:
    """Canonical local YYYY-MM-DD date stamp shared by patrol scheduling and weekly cleanup."""
    return _local_moment(now).strftime("%Y-%m-%d")


def _mask_steps(steps: Any) -> list[dict[str, str]]:
    if not isinstance(steps, list):
        return []
    masked: list[dict[str, str]] = []
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        masked.append(
            {
                "label": _clip_masked(step.get("label"), 140),
                "status": str(step.get("status") or "todo").strip(),
            }
        )
    return masked


def _clip_masked(text: Any, limit: int = 160) -> str:
    masked = mask_secrets(" ".join(str(text or "").split()))
    if len(masked) <= limit:
        return masked
    return masked[: max(limit - 1, 1)].rstrip() + "…"


def _extract_branch_hint(cwd: Optional[str]) -> Optional[str]:
    if not cwd:
        return None
    parts = [part for part in Path(cwd).parts if part not in ("/", "")]
    for idx, part in enumerate(parts):
        if "worktree" in part.lower() and idx + 1 < len(parts):
            return _clip_masked("/".join(parts[idx + 1 :]), 80)
    return None


def _evaluate_action_reminder(
    reminders: Mapping[str, Mapping[str, Any]],
    action_key: str,
    *,
    fingerprint: str = "",
    baseline_count: int = 0,
) -> tuple[int, bool, Optional[str]]:
    """Return ``(remind_count, is_parked, last_weekly_prompt_stamp)`` for one concrete action."""
    rec = reminders.get(action_key)
    if isinstance(rec, Mapping):
        stored_fp = str(rec.get("fingerprint") or "")
        if stored_fp and fingerprint and stored_fp != fingerprint:
            # Underlying action changed since last reminder -> fresh backoff window.
            return 0, False, None
        count = max(int(rec.get("remind_count") or 0), max(0, int(baseline_count or 0)))
        parked = rec.get("status") == "parked" or count >= ACTION_REMIND_PARK_THRESHOLD
        weekly_stamp = rec.get("last_weekly_prompt_stamp")
        return count, parked, str(weekly_stamp) if isinstance(weekly_stamp, str) else None
    count = max(0, int(baseline_count or 0))
    return count, count >= ACTION_REMIND_PARK_THRESHOLD, None


def collect_pending_obligations(
    store: DotStore,
    wm: Any = None,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Scan live WorkspaceManager tasks and active Focus actions needing user decision.

    Zero shadow tables for live task/focus state; action-level reminder counters
    park unacknowledged items after ``remind_count >= 2`` and surface them once
    in the Friday weekly cleanup summary.
    """
    from claude_hub.models.schemas import TaskPhase, WorkspaceTaskRecipe
    from claude_hub.services import workspace_manager as default_wm

    manager = wm or default_wm
    moment = _local_moment(now)
    today_stamp = moment.strftime("%Y-%m-%d")
    is_friday_cleanup = moment.weekday() == 4

    awaiting_acceptance: list[dict[str, Any]] = []
    needs_input: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    focus_waiting_on_user: list[dict[str, Any]] = []
    parked_actions: list[dict[str, Any]] = []
    friday_parked_review: list[dict[str, Any]] = []
    remindable_actions: list[dict[str, Any]] = []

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
    reminders = store.list_action_reminders() if store.home.exists() else {}

    def _record_parked(
        entry: dict[str, Any],
        *,
        action_key: str,
        kind: str,
        ref_id: str,
        label: str,
        remind_count: int,
        last_weekly_stamp: Optional[str],
    ) -> None:
        parked_entry = {
            **entry,
            "action_key": action_key,
            "kind": kind,
            "ref_id": ref_id,
            "label": label,
            "remind_count": remind_count,
            "status_state": "parked",
        }
        parked_actions.append(parked_entry)
        if is_friday_cleanup and last_weekly_stamp != today_stamp:
            friday_parked_review.append(parked_entry)

    for task in live_tasks:
        if getattr(task, "system_internal", False):
            continue
        status_val = getattr(
            getattr(task, "status", None), "value", str(getattr(task, "status", ""))
        )
        # Filter completed, archived, and zombie unstarted todo tasks.
        if status_val in ("done", "archived", "todo"):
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
        reports_map = getattr(manager, "reports", {})
        task_reports = (
            [
                rep
                for rep in reports_map.values()
                if rep.task_id == task.id and rep.workspace_id == task.workspace_id
            ]
            if isinstance(reports_map, dict)
            else []
        )
        has_decision_hold = getattr(task, "auto_accept_on_pass", None) is False or any(
            (
                getattr(rep, "requires_human_decision", False)
                or getattr(rep, "requires_human_judgment", False)
            )
            and (rep.review_cycle == getattr(task, "review_cycle", 0) or rep.review_cycle == 0)
            for rep in task_reports
        )
        is_readonly = not has_decision_hold and (
            bool(getattr(task, "readonly", False))
            or getattr(task, "recipe", None) == WorkspaceTaskRecipe.TRIAGE_DIAGNOSE
        )

        bucket: Optional[str] = None
        if reason in ("awaiting_acceptance", "review_skipped"):
            if not is_readonly:
                bucket = "awaiting_acceptance"
        elif (
            reason
            in (
                "worker_needs_input",
                "reviewer_needs_input",
                "review_failed_not_resumed",
            )
            or phase == TaskPhase.NEEDS_USER
        ):
            bucket = "needs_input"
        elif is_failed_state:
            bucket = "failed"

        if bucket is None:
            continue

        title = _clip_masked(getattr(task, "title", task.id), 140)
        masked_reason = _clip_masked(reason or status_val, 80)
        action_key = f"task:{task.id}:{bucket}"
        rev_marker = (
            getattr(task, "human_acceptance_requested_at", None)
            or getattr(task, "failed_at", None)
            or getattr(task, "review_completed_at", None)
            or ""
        )
        fingerprint = (
            f"{status_val}:{getattr(task, 'review_cycle', 0)}:{rev_marker}:{masked_reason}"
        )
        remind_count, is_parked, last_weekly_stamp = _evaluate_action_reminder(
            reminders,
            action_key,
            fingerprint=fingerprint,
        )
        entry: dict[str, Any] = {
            "task_id": task.id,
            "workspace_id": getattr(task, "workspace_id", ""),
            "title": title,
            "status": status_val,
            "reason": masked_reason,
            "action_key": action_key,
            "remind_count": remind_count,
            "status_state": "parked" if is_parked else "active",
        }
        if is_parked:
            _record_parked(
                entry,
                action_key=action_key,
                kind=f"task_{bucket}",
                ref_id=str(task.id),
                label=f"{title} ({masked_reason})",
                remind_count=remind_count,
                last_weekly_stamp=last_weekly_stamp,
            )
            continue

        if bucket == "awaiting_acceptance":
            awaiting_acceptance.append(entry)
        elif bucket == "needs_input":
            needs_input.append(entry)
        else:
            failed.append(entry)
        remindable_actions.append(
            {
                "action_key": action_key,
                "kind": f"task_{bucket}",
                "ref_id": str(task.id),
                "label": f"{title} ({masked_reason})",
                "fingerprint": fingerprint,
                "baseline_count": remind_count,
            }
        )

    if store.home.exists():
        for item in store.list_focus():
            if item.get("waiting_on") != "user":
                continue
            fid = str(item.get("id") or "").strip()
            if not fid:
                continue
            title = _clip_masked(item.get("title") or fid, 140)
            prio = item.get("priority", 3)
            raw_steps = [
                step
                for step in (item.get("steps") or [])
                if isinstance(step, dict) and str(step.get("label") or "").strip()
            ]
            active_steps = [step for step in raw_steps if step.get("status") == "active"]
            todo_steps = [step for step in raw_steps if step.get("status") == "todo"]
            actionable_steps = active_steps or todo_steps

            if actionable_steps:
                for step in actionable_steps:
                    step_label = _clip_masked(step.get("label"), 140)
                    step_hash = hashlib.sha1(step_label.encode("utf-8")).hexdigest()[:8]
                    action_key = f"focus:{fid}:step:{step_hash}"
                    fingerprint = f"{step.get('status')}:{step_label}"
                    remind_count, is_parked, last_weekly_stamp = _evaluate_action_reminder(
                        reminders,
                        action_key,
                        fingerprint=fingerprint,
                        baseline_count=0,
                    )
                    entry = {
                        "id": fid,
                        "focus_id": fid,
                        "action_key": action_key,
                        "title": title,
                        "action_label": step_label,
                        "priority": prio,
                        "remind_count": remind_count,
                        "status_state": "parked" if is_parked else "active",
                        "steps": _mask_steps([step]),
                    }
                    if is_parked:
                        _record_parked(
                            entry,
                            action_key=action_key,
                            kind="focus_step",
                            ref_id=fid,
                            label=f"{title}: {step_label}",
                            remind_count=remind_count,
                            last_weekly_stamp=last_weekly_stamp,
                        )
                    else:
                        focus_waiting_on_user.append(entry)
                        remindable_actions.append(
                            {
                                "action_key": action_key,
                                "kind": "focus_step",
                                "ref_id": fid,
                                "label": f"{title}: {step_label}",
                                "fingerprint": fingerprint,
                                "baseline_count": remind_count,
                            }
                        )
            else:
                action_key = f"focus:{fid}"
                baseline = max(0, int(item.get("remind_count") or 0))
                why_masked = _clip_masked(item.get("why") or "", 120)
                fingerprint = f"{title}:{why_masked}:user"
                remind_count, is_parked, last_weekly_stamp = _evaluate_action_reminder(
                    reminders,
                    action_key,
                    fingerprint=fingerprint,
                    baseline_count=baseline,
                )
                entry = {
                    "id": fid,
                    "focus_id": fid,
                    "action_key": action_key,
                    "title": title,
                    "priority": prio,
                    "remind_count": remind_count,
                    "status_state": "parked" if is_parked else "active",
                    "steps": _mask_steps(item.get("steps") or []),
                }
                if is_parked:
                    _record_parked(
                        entry,
                        action_key=action_key,
                        kind="focus",
                        ref_id=fid,
                        label=title,
                        remind_count=remind_count,
                        last_weekly_stamp=last_weekly_stamp,
                    )
                else:
                    focus_waiting_on_user.append(entry)
                    remindable_actions.append(
                        {
                            "action_key": action_key,
                            "kind": "focus",
                            "ref_id": fid,
                            "label": title,
                            "fingerprint": fingerprint,
                            "baseline_count": remind_count,
                            "sync_focus_id": fid,
                        }
                    )

    total = len(awaiting_acceptance) + len(needs_input) + len(failed) + len(focus_waiting_on_user)
    return {
        "total": total,
        "awaiting_acceptance": awaiting_acceptance,
        "needs_input": needs_input,
        "failed": failed,
        "focus_waiting_on_user": focus_waiting_on_user,
        "parked_actions": parked_actions,
        "friday_parked_review": friday_parked_review,
        "is_friday_cleanup": is_friday_cleanup,
        "remindable_actions": remindable_actions,
    }


def _collect_hot_manual_chats(
    store: DotStore,
    wm: Any = None,
    tm: Any = None,
    *,
    now: Optional[datetime] = None,
    hot_hours: float = DEFAULT_ATTENTION_HOT_HOURS,
    dot_tab_id: Optional[str] = None,
    feishu_triage_tab_ids: Optional[set[str]] = None,
    stream_summaries: Optional[Mapping[str, Any]] = None,
) -> tuple[list[dict[str, Any]], int]:
    """Collect recent manual mainline Chats (48h hot window), clustered by workspace/project."""
    from claude_hub.services import ttyd_manager as default_tm
    from claude_hub.services import workspace_manager as default_wm
    from claude_hub.services.agent_stream.store import (
        AgentStreamStore,
        read_stream_summaries_batch_sync,
    )
    from claude_hub.services.feishu_triage_cleanup import (
        collect_feishu_triage_tab_ids,
        is_feishu_triage_tab,
    )
    from claude_hub.services.terminal_runtime.manager.status import tab_stream_identity

    manager = wm or default_wm
    tab_manager = tm or default_tm
    moment_utc = _as_utc(now) or datetime.now(timezone.utc)
    cutoff = moment_utc - timedelta(hours=max(0.0, float(hot_hours)))

    try:
        raw_tabs = list(tab_manager.list_tabs()) if hasattr(tab_manager, "list_tabs") else []
    except Exception:
        raw_tabs = []
    if not raw_tabs:
        return [], 0

    resolved_dot_tab = dot_tab_id
    if resolved_dot_tab is None and store.home.exists():
        try:
            resolved_dot_tab = store.read_state().get("tab_id")
        except Exception:
            resolved_dot_tab = None

    # Identify tabs owned by system_internal tasks or managed sessions.
    internal_session_ids: set[str] = set()
    internal_tab_ids: set[str] = set()
    for task in getattr(manager, "tasks", {}).values():
        if getattr(task, "system_internal", False):
            sid = getattr(task, "session_id", None)
            if isinstance(sid, str) and sid:
                internal_session_ids.add(sid)
    for sess in getattr(manager, "sessions", {}).values():
        if sess.id in internal_session_ids or getattr(sess, "ephemeral", False):
            tid = getattr(sess, "tab_id", None)
            if isinstance(tid, str) and tid:
                internal_tab_ids.add(tid)

    if feishu_triage_tab_ids is None:
        try:
            feishu_ids = collect_feishu_triage_tab_ids()
        except Exception:
            feishu_ids = set()
    else:
        feishu_ids = set(feishu_triage_tab_ids)

    candidates: list[Any] = []
    for tab in raw_tabs:
        tab_id = str(getattr(tab, "id", "") or "")
        if not tab_id or tab_id == resolved_dot_tab or tab_id in internal_tab_ids:
            continue
        if getattr(tab, "archived", False):
            continue
        if getattr(tab, "system_internal", False):
            continue
        if getattr(tab, "subagent_id", None) or getattr(tab, "parent_tab_id", None):
            continue
        if getattr(tab, "workspace_role", None) is not None or getattr(
            tab, "managed_session_id", None
        ):
            continue
        kind_raw = getattr(tab, "session_kind", None)
        kind_val = getattr(kind_raw, "value", str(kind_raw or "chat")).lower()
        if kind_val != "chat":
            continue
        lowered_name = str(getattr(tab, "name", "") or "").strip().lower()
        if any(lowered_name.startswith(prefix) for prefix in _INTERNAL_TAB_NAME_PREFIXES):
            continue
        candidates.append(tab)

    if not candidates:
        return [], 0

    summaries: Mapping[str, Any]
    if stream_summaries is not None:
        summaries = stream_summaries
    else:
        summary_targets: dict[str, Path] = {}
        for tab in candidates:
            ws_ns, sess_ns = tab_stream_identity(
                tab.id,
                getattr(tab, "workspace_id", None),
                getattr(tab, "managed_session_id", None),
            )
            summary_targets[tab.id] = AgentStreamStore(ws_ns, sess_ns).path
        try:
            summaries = read_stream_summaries_batch_sync(summary_targets)
        except Exception:
            summaries = {}

    workspaces = getattr(manager, "workspaces", {}) or {}
    find_ws = getattr(manager, "find_workspace_for_local_path", None)
    cwd_ws_cache: dict[str, tuple[Optional[str], Optional[str]]] = {}

    hot_entries: list[tuple[datetime, dict[str, Any]]] = []
    for tab in candidates:
        summary = summaries.get(tab.id)
        if is_feishu_triage_tab(tab, feishu_ids):
            # Auto-created Feishu /ai and realtime triage windows are excluded from
            # manual mainline attention once finished (kept only if explicitly flagged active).
            is_still_running = bool(
                getattr(tab, "is_working", False) or getattr(tab, "has_unfinished_turn", False)
            )
            if not is_still_running:
                continue

        excerpt_obj = getattr(summary, "excerpt", None) if summary is not None else None
        timestamps = [
            _as_utc(getattr(summary, "last_activity_at", None)) if summary is not None else None,
            _as_utc(getattr(excerpt_obj, "written_at", None)) if excerpt_obj is not None else None,
            _as_utc(getattr(tab, "last_viewed_at", None)),
            _as_utc(getattr(tab, "created_at", None)),
        ]
        valid_ts = [ts for ts in timestamps if ts is not None]
        latest = max(valid_ts) if valid_ts else None
        if latest is None or latest < cutoff:
            continue

        cwd = str(getattr(tab, "cwd", "") or "").strip()
        ws_id = getattr(tab, "workspace_id", None) or getattr(tab, "display_workspace_id", None)
        ws_name = getattr(tab, "workspace_name", None) or getattr(
            tab, "display_workspace_name", None
        )
        if not ws_id and cwd and callable(find_ws):
            if cwd not in cwd_ws_cache:
                try:
                    matched = find_ws(cwd)
                    cwd_ws_cache[cwd] = (
                        (matched.id, matched.name) if matched is not None else (None, None)
                    )
                except Exception:
                    cwd_ws_cache[cwd] = (None, None)
            ws_id, found_name = cwd_ws_cache[cwd]
            if not ws_name and found_name:
                ws_name = found_name
        if ws_id and not ws_name and ws_id in workspaces:
            ws_name = getattr(workspaces[ws_id], "name", None)

        if ws_name:
            project = _clip_masked(ws_name, 64)
        elif cwd and cwd not in ("/", str(Path.home())):
            project = _clip_masked(Path(cwd).name or cwd, 64)
        else:
            project = "General"

        raw_excerpt = getattr(excerpt_obj, "text", None) if excerpt_obj is not None else None
        entry = {
            "tab_id": tab.id,
            "title": _clip_masked(getattr(tab, "name", "") or "Untitled", 90),
            "project": project,
            "workspace_id": ws_id,
            "last_activity_at": latest.isoformat(),
            "summary": _clip_masked(raw_excerpt, 140) if raw_excerpt else "",
            "branch": _extract_branch_hint(cwd),
        }
        hot_entries.append((latest, entry))

    hot_entries.sort(key=lambda pair: pair[0], reverse=True)
    limited = [entry for _, entry in hot_entries[:_MAX_ATTENTION_TOTAL_CHATS]]

    by_project: dict[str, list[dict[str, Any]]] = defaultdict(list)
    project_ws_id: dict[str, Optional[str]] = {}
    project_order: list[str] = []
    for entry in limited:
        proj = entry["project"]
        if proj not in by_project:
            if len(project_order) >= _MAX_ATTENTION_PROJECTS:
                continue
            project_order.append(proj)
            project_ws_id[proj] = entry.get("workspace_id")
        if len(by_project[proj]) < _MAX_ATTENTION_CHATS_PER_PROJECT:
            by_project[proj].append(entry)

    clustered = [
        {
            "project": proj,
            "workspace_id": project_ws_id.get(proj),
            "chats": by_project[proj],
        }
        for proj in project_order
    ]
    return clustered, len(hot_entries)


def build_unified_attention_snapshot(
    store: DotStore,
    wm: Any = None,
    tm: Any = None,
    *,
    now: Optional[datetime] = None,
    hot_hours: float = DEFAULT_ATTENTION_HOT_HOURS,
    dot_tab_id: Optional[str] = None,
    feishu_triage_tab_ids: Optional[set[str]] = None,
    stream_summaries: Optional[Mapping[str, Any]] = None,
    obligations: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build the unified attention truth source across manual Chats and pending decisions.

    All emitted strings are scrubbed with ``mask_secrets``.
    """
    moment = _local_moment(now)
    resolved_obligations = (
        obligations
        if obligations is not None
        else collect_pending_obligations(store, wm, now=moment)
    )
    clustered_chats, active_chat_count = _collect_hot_manual_chats(
        store,
        wm,
        tm,
        now=moment,
        hot_hours=hot_hours,
        dot_tab_id=dot_tab_id,
        feishu_triage_tab_ids=feishu_triage_tab_ids,
        stream_summaries=stream_summaries,
    )

    summary_lines: list[str] = []
    if clustered_chats:
        summary_lines.append(f"Active manual chats (last {int(hot_hours)}h): {active_chat_count}")
        for group in clustered_chats:
            chat_bits = []
            for chat in group["chats"]:
                tail = f": {chat['summary']}" if chat.get("summary") else ""
                chat_bits.append(f"{chat['title']}{tail}")
            summary_lines.append(f"- [{group['project']}] " + " | ".join(chat_bits))
    friday_review = resolved_obligations.get("friday_parked_review") or []
    if friday_review:
        summary_lines.append(
            f"Friday weekly cleanup (parked after >=2 reminders; ask keep/drop): {len(friday_review)}"
        )
        for item in friday_review:
            summary_lines.append(f"- [parked] {item.get('label') or item.get('title')}")

    rendered_summary = mask_secrets("\n".join(summary_lines))
    return {
        **resolved_obligations,
        "generated_at": moment.isoformat(),
        "hot_window_hours": float(hot_hours),
        "active_chats_by_project": clustered_chats,
        "active_chat_count": active_chat_count,
        "active_topics": [],
        "rendered_summary": rendered_summary,
    }


def advance_patrol_action_reminders(
    store: DotStore,
    remindable_actions: list[dict[str, Any]],
    *,
    stamp: str,
    friday_action_keys: Optional[list[str]] = None,
) -> int:
    """Advance action-level reminder counters and keep step-less Focus counters in sync."""
    if not store.home.exists():
        return 0
    advanced = 0
    focus_by_id = {str(item.get("id") or ""): item for item in store.list_focus()}
    for action in remindable_actions:
        if not isinstance(action, Mapping):
            continue
        action_key = str(action.get("action_key") or "").strip()
        if not action_key:
            continue
        rec = store.advance_action_reminder(
            action_key,
            kind=str(action.get("kind") or "action"),
            ref_id=str(action.get("ref_id") or ""),
            label=str(action.get("label") or action_key),
            fingerprint=str(action.get("fingerprint") or ""),
            stamp=stamp,
            baseline_count=int(action.get("baseline_count") or 0),
        )
        advanced += 1
        sync_focus_id = action.get("sync_focus_id")
        if isinstance(sync_focus_id, str) and sync_focus_id:
            live_focus = focus_by_id.get(sync_focus_id)
            if live_focus and live_focus.get("waiting_on") == "user":
                store.update_focus(sync_focus_id, remind_count=int(rec["remind_count"]))
    if friday_action_keys:
        store.mark_weekly_cleanup_prompted(friday_action_keys, stamp=stamp)
    return advanced


def apply_morning_patrol_scan(
    store: DotStore,
    wm: Any = None,
    *,
    stamp: str,
    advance_reminders: bool = True,
    emit_event: bool | None = None,
    tm: Any = None,
    now: Optional[datetime] = None,
    stream_summaries: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Scan unified attention + obligations and optionally advance reminders + emit morning event."""
    result = build_unified_attention_snapshot(
        store,
        wm,
        tm,
        now=now,
        stream_summaries=stream_summaries,
    )
    should_emit = advance_reminders if emit_event is None else emit_event
    if advance_reminders:
        advance_patrol_action_reminders(
            store,
            list(result.get("remindable_actions") or []),
            stamp=stamp,
            friday_action_keys=[
                str(item.get("action_key") or "")
                for item in (result.get("friday_parked_review") or [])
                if item.get("action_key")
            ],
        )

    has_signal = bool(
        result["total"] > 0 or result["active_chat_count"] > 0 or result["friday_parked_review"]
    )
    if should_emit and has_signal and store.home.exists():
        parts: list[str] = []
        if result["awaiting_acceptance"]:
            parts.append(f"{len(result['awaiting_acceptance'])} awaiting acceptance")
        if result["needs_input"]:
            parts.append(f"{len(result['needs_input'])} needing user input")
        if result["failed"]:
            parts.append(f"{len(result['failed'])} failed/stalled")
        if result["focus_waiting_on_user"]:
            parts.append(f"{len(result['focus_waiting_on_user'])} Focus item(s) waiting on user")
        if result["active_chat_count"]:
            parts.append(f"{result['active_chat_count']} active 48h chat(s)")
        if result["friday_parked_review"]:
            parts.append(
                f"{len(result['friday_parked_review'])} parked item(s) for Friday keep/drop review"
            )
        summary = mask_secrets("Pending obligations: " + ", ".join(parts))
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
    review_cycle = getattr(task, "review_cycle", 1)
    is_auto_accepted_done = (
        status == "done" and getattr(task, "closed_reason", None) == "auto_accepted_on_review_pass"
    )
    if is_auto_accepted_done:
        auto_review = _auto_accepted_review_report(task, reports)
        auto_event_key = f"task_done_auto_accepted:{task_id}:{review_cycle}"
        already_announced_auto = (
            item.get("announced_status") == "done"
            and item.get("announced_review_cycle") == review_cycle
            and not rerun
        )
        if not already_announced_auto:
            existing_auto = next(
                (
                    event
                    for event in service.store.list_inbox(unread_only=False)
                    if event.get("key") == auto_event_key
                ),
                None,
            )
            worker_result = _reviewed_worker_return(task, reports) or result
            if existing_auto is not None:
                changes["result_card"] = existing_auto.get("card_id")
            else:
                card = service._result_card(
                    item,
                    status,
                    worker_result,
                    final_review=auto_review,
                    auto_accepted=True,
                )
                changes["result_card"] = card.id
                summary_src = (
                    _report_summary_text(auto_review, auto_review.message)
                    if auto_review is not None
                    else _report_summary_text(worker_result)
                )
                tail = f" — {_first_line(summary_src, 200)}" if summary_src else ""
                notices.append(
                    (
                        "task_done",
                        f"Status: done (auto-accepted). {_first_line(title, 80)}{tail}",
                        card.id,
                    )
                )
            changes.update(
                announced_report_id=getattr(worker_result, "id", result_id),
                announced_status="done",
                announced_review_cycle=review_cycle,
                review_due=False,
            )
    elif (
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
            else (
                f"task_done_auto_accepted:{task_id}:{review_cycle}"
                if kind == "task_done" and is_auto_accepted_done
                else f"{kind}:{key}"
            )
        )
        service.store.add_inbox(kind, text, task_id=task_id, key=event_key, **extra_event)
    if changes:
        service.store.upsert_work(task_id, **changes)
    if notices:
        service._wake_pending = True
    return len(notices)
