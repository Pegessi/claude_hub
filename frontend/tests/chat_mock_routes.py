"""Shared mock-API helpers for isolated Playwright browser acceptance runners."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote

_TAB_EFFICIENCY_RE = re.compile(r"^/api/tabs/([^/]+)/efficiency$")
_TAB_BACKGROUND_TASKS_RE = re.compile(r"^/api/tabs/([^/]+)/background-tasks$")
_TAB_CHILD_WORK_EVENTS_RE = re.compile(r"^/api/tabs/([^/]+)/child-work/events$")


def recent_iso_utc(offset_seconds: int = -60) -> str:
    """Return an ISO-8601 UTC timestamp near now so hot-window sidebar fixtures stay hot."""
    dt = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def empty_board_overview() -> dict[str, Any]:
    return {
        "workspaces": [],
        "tasks": [],
        "reports": [],
        "sessions": [],
        "task_lifecycles": {},
        "attention_counts": {},
    }


def empty_token_usage(as_of: str | None = None) -> dict[str, Any]:
    """Return an empty payload matching backend ``TokenUsageResponse``."""
    stamp = as_of or recent_iso_utc()
    zero_totals = {
        "input": 0,
        "uncached_input": 0,
        "cached": 0,
        "cache_write": 0,
        "output": 0,
        "reasoning": 0,
        "total": 0,
        "gross_total": 0,
    }
    return {
        "as_of": stamp,
        "time_range": "all",
        "timezone": "Asia/Shanghai",
        "today_date": stamp[:10],
        "today_totals": dict(zero_totals),
        "today_main_totals": dict(zero_totals),
        "today_child_totals": dict(zero_totals),
        "today_turns": 0,
        "today_models": 0,
        "totals": dict(zero_totals),
        "main_totals": dict(zero_totals),
        "child_totals": dict(zero_totals),
        "total_chats": 0,
        "total_tasks": 0,
        "total_turns": 0,
        "metered_turns": 0,
        "unmetered_turns": 0,
        "coverage": "no_turns",
        "by_provider": [],
        "by_model": [],
        "by_chat": [],
        "by_task": [],
        "child_agents": [],
        "daily_series": [],
        "windows": {},
    }


def empty_tab_efficiency(tab_id: str) -> dict[str, Any]:
    return {
        "tab_id": tab_id,
        "snapshot": {
            "efficiency_state": "healthy",
            "advisory_reason": None,
            "last_call_input_tokens": None,
            "first_call_input_tokens": None,
            "peak_call_input_tokens": None,
            "last_call_cache_hit_ratio": None,
            "compaction_count": 0,
            "novel_progress_count": 0,
            "tool_calls_total": 0,
            "unique_call_ratio": 1.0,
            "err_streak": 0,
            "read_stall_streak": 0,
            "poll_blocked_seconds": 0.0,
            "poll_time_ratio": 0.0,
            "avg_recent_step_llm_ms": None,
            "baseline_step_llm_ms": None,
            "idle_seconds": 0.0,
            "turn_in_flight": False,
            "recent_steps_brief": [],
        },
        "banner": {
            "should_show": False,
            "reason": None,
            "reasons": [],
            "severity": "none",
            "headline": "",
            "detail": "",
            "cta_label": "",
        },
        "predecessor_tab_id": None,
        "successor_tab_ids": [],
    }


async def try_fulfill_ambient_chat_api(route: Any, method: str, path: str) -> bool:
    """Fulfill background shell/dock/efficiency APIs polled by every Chat SPA shell.

    Returns True when the request matched an ambient background endpoint and was
    fulfilled; callers keep failing closed (HTTP 501) for every other unknown path.
    """
    if method != "GET":
        return False
    if path == "/api/workspaces/board-overview":
        body: Any = empty_board_overview()
    elif _TAB_BACKGROUND_TASKS_RE.match(path):
        body = []
    elif efficiency_match := _TAB_EFFICIENCY_RE.match(path):
        body = empty_tab_efficiency(unquote(efficiency_match.group(1)))
    elif _TAB_CHILD_WORK_EVENTS_RE.match(path):
        try:
            await route.fulfill(
                status=200,
                content_type="text/event-stream",
                body='event: hello\ndata: {"revision": 0}\n\n',
            )
        except AssertionError:
            pass
        return True
    else:
        return False
    try:
        await route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(body),
        )
    except AssertionError:
        pass
    return True
