"""Payload-level forensic root-cause mining and before/after window verification.

Strictly read-only over `~/.claude_hub/storage.sqlite3` (or the active Hub SQLite store).
Transforms macro timing distribution into specific, evidence-backed optimization playbooks
and provides objective window-vs-window comparison (`timing compare`) with sample-size
guardrails.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..models.schema_domains import session_timing as _st
from .session_timing import _window_bounds, analyze_timing_overview_sync
from .session_timing_detectors import (
    _CONTEXT_RERUN_TOKENS,
    _CONTEXT_TOKENS_WARN,
    _EXEC_TOOL_CALL_RE,
    _FIRST_TURN_CHARS_HIGH,
    _FIRST_TURN_CHARS_WARN,
    _FIRST_TURN_UNCACHED_PER_STEP_WARN,
    _ORPHAN_GRACE,
    _PREFILL_TOKENS_PER_MS,
    _QUEUE_ACTIONABLE_CAP_MS,
    _SEARCH_TOOLS,
    _SHELL_TOOLS,
    _SUBAGENT_TOOLS,
    _SYSTEM_INTERRUPT_RE,
    MASO_EXEC_ROUND_TRIP_MS,
    _Activity,
    _classify_failure,
    _classify_slow_cmd,
    _collect_queue_stalls,
    _count_liveness_attention,
    _extract_cmd,
    _extract_error_tail,
    _iso,
    _parse_inbox_ts,
    _scan_exec_script,
    _sort_key_for_playbook,
)
from .session_timing_diagnosis import format_duration_ms
from .session_timing_parser import (
    _load_hub_meta,
    _open_db,
    _parse_iso_dt,
    _resolve_session_metadata,
    resolve_turn_origin_from_event,
)
from .session_timing_playbooks import PlaybookInputs, build_playbooks, rank_playbooks
from .session_timing_rollup import (
    FORENSIC_DISTILL_VERSION,
    load_forensic_turns_cached,
    load_stream_index_fast,
    open_rollup_db,
)
from .token_usage_helpers import (
    _session_id_from_stream_name,
    normalize_time_range,
    resolve_usage_timezone,
)


def analyze_forensic_insights_sync(
    *,
    time_range: Optional[str] = "7d",
    provider: Optional[str] = None,
    include_automated: bool = False,
    tz: Optional[str] = None,
    utc_offset_minutes: Optional[int] = None,
    as_of_date: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    max_sessions: int = 200,
    db_path: Optional[Path] = None,
) -> _st.TimingInsightsReport:
    """Mine concrete, evidence-backed optimization playbooks and forensic tables."""
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    norm_range = normalize_time_range(time_range or "7d")
    target_tz, tz_label = resolve_usage_timezone(tz, utc_offset_minutes)
    start_d, end_d = _window_bounds(norm_range, target_tz, as_of_date)
    if start_date:
        start_d = date.fromisoformat(start_date)
    if end_date:
        end_d = date.fromisoformat(end_date)
    if start_d is not None and end_d is not None and start_d > end_d:
        raise ValueError(f"start_date ({start_d}) must not be after end_date ({end_d})")

    prune_cutoff_utc: Optional[datetime] = None
    if start_d is not None:
        prune_cutoff_utc = datetime(
            start_d.year, start_d.month, start_d.day, tzinfo=target_tz
        ).astimezone(timezone.utc) - timedelta(hours=1)

    prov_filter = (provider or "").strip().lower()

    with _open_db(db_path) as (db, db_key):
        if db is None:
            return _st.TimingInsightsReport(
                generated_at=now_iso,
                window=norm_range,
                start_date=start_d.isoformat() if start_d else None,
                end_date=end_d.isoformat() if end_d else None,
                timezone=tz_label,
                provider=prov_filter or None,
                include_automated=include_automated,
            )

        hub_meta = _load_hub_meta(db, explicit_db_path=db_path is not None)
        subagent_tab_ids: set[str] = set()
        for child_list in hub_meta.child_tabs_by_parent.values():
            subagent_tab_ids.update(child_list)

        turns_scanned = 0
        slow_by_cat: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {
                "calls": 0,
                "failed_calls": 0,
                "total_ms": 0,
                "by_provider": Counter(),
            }
        )
        slow_calls: List[_st.SlowCommandRecord] = []
        fail_clusters: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {
                "label": "",
                "count": 0,
                "total_ms": 0,
                "providers": Counter(),
                "tools": Counter(),
                "examples": [],
            }
        )
        serial_turns: List[_st.SerialChainTurnRecord] = []
        serial_by_provider: Dict[str, Dict[str, int]] = defaultdict(
            lambda: {
                "turns": 0,
                "single_steps": 0,
                "total_steps": 0,
                "inter_step_wait_ms": 0,
            }
        )
        cancel_by_bucket: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {"count": 0, "sunk_ms": 0, "providers": Counter()}
        )
        cancel_turns: List[_st.CancelAutopsyTurnRecord] = []
        provider_errors: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {"label": "", "count": 0, "providers": Counter(), "examples": []}
        )
        long_tasks: List[Dict[str, Any]] = []

        # --- recency anchor: everything observed at/after this instant is "still active". ---
        # Clamped to "now": for a window ending today the anchor stays a sliding 24h, otherwise
        # yesterday's still-unfixed problem would look inactive after midnight.
        window_end_dt = datetime.now(timezone.utc)
        if end_d is not None:
            window_end_dt = min(
                window_end_dt,
                datetime(end_d.year, end_d.month, end_d.day, tzinfo=target_tz).astimezone(
                    timezone.utc
                )
                + timedelta(days=1),
            )
        active_since = window_end_dt - timedelta(hours=24)

        def _new_activity() -> _Activity:
            return _Activity(window_end=window_end_dt, active_since=active_since)

        # --- upgraded detection state ---
        maso_exec_patterns: List[_st.MasoExecPatternRecord] = []
        exec_polling: List[_st.ExecPollingRecord] = []
        interrupted_turns: List[_st.InterruptedTurnRecord] = []
        retry_stalls: List[_st.TurnRetryStallRecord] = []

        context_pressure: List[_st.ContextPressureRecord] = []
        session_injection: Dict[str, _st.FirstTurnInjectionRecord] = {}
        # Turn-1 provider usage per session: the only fixed-preamble signal available on human
        # Chats, whose `turn_started.summary` is just the user's message.
        first_turn_usage: Dict[str, Tuple[int, int, int, datetime]] = {}
        session_first_at: Dict[str, datetime] = {}
        providers_seen: Counter[str] = Counter()

        act_serial = _new_activity()
        act_serial_exec = _new_activity()
        act_sync_poll = _new_activity()
        act_exec_poll = _new_activity()
        act_interrupted = _new_activity()
        act_retry = _new_activity()
        act_payload = _new_activity()
        act_injection = _new_activity()
        act_context = _new_activity()
        act_task = _new_activity()
        act_delivery = _new_activity()
        act_search = _new_activity()
        act_env = _new_activity()
        act_queue = _new_activity()
        act_exec_payload = _new_activity()

        maso_exec_calls = 0
        maso_exec_single_call_steps = 0
        maso_exec_unbatched_inner = 0
        maso_exec_polling_calls = 0
        maso_exec_polling_ms = 0
        interrupted_count = 0
        interrupted_sunk_ms = 0
        interrupted_24h_sunk_ms = 0
        noncompleted_sunk_ms = 0
        retry_stall_ms = 0
        condense_events = 0
        context_bloat_turns = 0
        serial_code_mode_steps = 0
        serial_single_steps_total = 0
        serial_inter_wait_total = 0
        serial_residual_steps = 0
        serial_residual_wait_ms = 0
        # Only turns that actually emit a playbook entry, so `occurrence_count` equals the sum
        # of `provider_occurrences` and matches the wait the impact is priced from.
        priced_residual_steps = 0
        priced_residual_wait_ms = 0
        active_24h_single_steps = 0
        active_24h_turn_count = 0
        latest_issue_at: Optional[datetime] = None
        turn_retry_stall_by_provider: Dict[str, int] = defaultdict(int)

        def _note_issue(at: Optional[datetime]) -> None:
            nonlocal latest_issue_at
            if at is not None and (latest_issue_at is None or at > latest_issue_at):
                latest_issue_at = at

        with open_rollup_db(db_key) as rollup_db:
            index_entries = load_stream_index_fast(
                db,
                rollup_db,
                only_terminal_tabs=not include_automated,
                resolve_turn_origin_fn=resolve_turn_origin_from_event,
            )

            candidate_streams: List[
                Tuple[
                    float,
                    int,
                    str,
                    bytes,
                    str,
                    str,
                    str,
                    Dict[str, Tuple[int, datetime, str, str]],
                ]
            ] = []
            for entry in index_entries:
                if not entry.turn_starts:
                    continue
                lev_dt = _parse_iso_dt(entry.last_created_at)
                if (
                    prune_cutoff_utc is not None
                    and lev_dt is not None
                    and lev_dt < prune_cutoff_utc
                ):
                    continue

                session_key = _session_id_from_stream_name(entry.stream_name)
                tid = (
                    session_key[len("terminal-tab-") :]
                    if session_key.startswith("terminal-tab-")
                    else session_key
                )
                tab_rec = hub_meta.tabs.get(tid) or {}
                sprov = str(tab_rec.get("agent_type") or entry.last_agent_type or "").lower()
                stitle, surface, _, _, _ = _resolve_session_metadata(
                    session_key,
                    tid if session_key.startswith("terminal-tab-") else None,
                    sprov,
                    hub_meta,
                )
                if not include_automated:
                    if (
                        tid in subagent_tab_ids
                        or tid in hub_meta.subagents_by_tab
                        or surface in ("subagent_chat", "workspace_session")
                        or tab_rec.get("session_kind") in ("goal", "workspace", "subagent")
                    ):
                        continue

                eligible_turns: Dict[str, Tuple[int, datetime, str, str]] = {}
                latest_eligible_ts = 0.0
                for seq_s, tid_s, c_iso, ev_prov, t_origin, t_human in entry.turn_starts:
                    t_prov = (sprov or ev_prov).lower()
                    if prov_filter and t_prov != prov_filter:
                        continue
                    if not include_automated and not t_human:
                        continue
                    dt0 = _parse_iso_dt(c_iso)
                    if dt0 is None:
                        continue
                    d_loc = dt0.astimezone(target_tz).date()
                    if start_d is not None and d_loc < start_d:
                        continue
                    if end_d is not None and d_loc > end_d:
                        continue
                    eligible_turns[tid_s] = (seq_s, dt0, t_prov, t_origin)
                    ts_val = dt0.timestamp()
                    if ts_val > latest_eligible_ts:
                        latest_eligible_ts = ts_val

                if eligible_turns:
                    candidate_streams.append(
                        (
                            latest_eligible_ts,
                            entry.stream_id,
                            tid,
                            entry.dictionary,
                            stitle,
                            sprov,
                            entry.fingerprint,
                            eligible_turns,
                        )
                    )

            candidate_streams.sort(key=lambda item: (item[0], item[1]), reverse=True)
            capped_streams = candidate_streams[: max(1, max_sessions)]

            cached_forensic_fps: Dict[int, str] = {}
            if rollup_db is not None and capped_streams:
                try:
                    for f_sid, f_fp in rollup_db.execute(
                        "SELECT stream_id, fingerprint FROM stream_forensic_cache"
                    ).fetchall():
                        cached_forensic_fps[int(f_sid)] = str(f_fp)
                except sqlite3.Error:
                    cached_forensic_fps = {}

            pending_forensic_writes: List[Tuple[int, str, bytes]] = []
            distilled_streams: List[
                Tuple[
                    str,
                    str,
                    Dict[str, Tuple[int, datetime, str, str]],
                    Dict[str, List[Tuple[int, str, str, Dict[str, Any]]]],
                ]
            ] = []
            for _, sid, tab_id, zbytes, stitle, _sprov, fp, eligible_turns in capped_streams:
                distilled_by_turn = load_forensic_turns_cached(
                    db,
                    rollup_db,
                    stream_id=sid,
                    zbytes=zbytes,
                    fingerprint=fp,
                    extract_cmd_fn=_extract_cmd,
                    extract_err_tail_fn=_extract_error_tail,
                    pending_writes=pending_forensic_writes,
                    cached_forensic_fps=cached_forensic_fps,
                    distill_version=FORENSIC_DISTILL_VERSION,
                    exec_scan_fn=_scan_exec_script,
                )
                distilled_streams.append((tab_id, stitle, eligible_turns, distilled_by_turn))

            if rollup_db is not None and pending_forensic_writes:
                try:
                    with rollup_db:
                        rollup_db.executemany(
                            """INSERT OR REPLACE INTO stream_forensic_cache
                               (stream_id, fingerprint, forensic_zblob)
                               VALUES (?, ?, ?)""",
                            pending_forensic_writes,
                        )
                except sqlite3.Error:
                    pass

        for tab_id, stitle, eligible_turns, distilled_by_turn in distilled_streams:
            for turn_id, (min_seq_turn, t0, turn_prov, turn_origin) in eligible_turns.items():
                _ = turn_origin
                evs = distilled_by_turn.get(turn_id)
                if not evs:
                    continue
                parsed: List[Tuple[int, str, datetime, Dict[str, Any]]] = []
                for seq, kind, c_iso, meta in evs:
                    if seq < min_seq_turn:
                        continue
                    if not turn_prov and meta.get("agent_type"):
                        turn_prov = str(meta["agent_type"]).lower()
                    dt = _parse_iso_dt(c_iso)
                    if dt is not None:
                        parsed.append((seq, kind, dt, meta))
                    if kind == "turn_completed":
                        break

                if not parsed:
                    continue

                t_end = parsed[-1][2]
                turn_ms = max(0, int((t_end - t0).total_seconds() * 1000))
                turns_scanned += 1

                open_tools: Dict[str, Tuple[datetime, str, str]] = {}
                turn_status = "incomplete"
                turn_err_msg = ""
                last_event_desc = "waiting_llm"
                tool_steps: List[Tuple[datetime, datetime, List[str]]] = []
                cur_step_tools: List[str] = []
                cur_step_start: Optional[datetime] = None
                # --- upgraded per-turn capture ---
                exec_scans: Dict[str, Dict[str, Any]] = {}
                exec_started_at: Dict[str, datetime] = {}
                turn_exec_all: List[Dict[str, Any]] = []
                turn_summary_chars = 0
                turn_attachments = 0
                turn_meta_origin = turn_origin
                turn_interrupted_from = ""
                turn_restart_ids: set[str] = set()
                retry_open_at: Optional[datetime] = None
                retry_span_ms = 0
                turn_retry_count = 0
                turn_retry_text = ""
                turn_condense = 0
                turn_prompt_tokens = 0
                turn_prompt_cached = 0
                sys_cause = ""
                turn_error_msgs: List[str] = []
                turn_delivery_seen = False

                for seq, kind, dt, meta in parsed:
                    if meta.get("sub"):
                        continue
                    if retry_open_at is not None and not (
                        kind == "status" and str(meta.get("pstatus") or "") == "retrying"
                    ):
                        # A retry stall is a contiguous silent span: close it at the first event
                        # that shows progress instead of spanning the whole turn between retries.
                        retry_span_ms += max(0, int((dt - retry_open_at).total_seconds() * 1000))
                        retry_open_at = None

                    if kind == "turn_started":
                        turn_summary_chars = int(meta.get("summary_chars") or 0)
                        turn_attachments = int(meta.get("attachments") or 0)
                        if meta.get("origin"):
                            turn_meta_origin = str(meta["origin"])
                        if meta.get("interrupted_turn_id"):
                            turn_interrupted_from = str(meta["interrupted_turn_id"])
                        if meta.get("restart_id"):
                            turn_restart_ids.add(str(meta["restart_id"]))
                        continue

                    if kind == "status":
                        pstatus = str(meta.get("pstatus") or "")
                        stext = str(meta.get("text") or "")
                        if pstatus == "retrying":
                            if retry_open_at is None:
                                retry_open_at = dt
                            turn_retry_count = max(turn_retry_count, int(meta.get("retries") or 0))
                            if stext:
                                turn_retry_text = stext
                        elif pstatus == "context_condensing":
                            # Only the start marker counts: `context_condensed` is the paired
                            # completion of the same event and used to be counted twice.
                            turn_condense += 1
                        continue

                    if kind == "tool_call_started":
                        cid = str(meta.get("cid") or f"seq-{seq}")
                        tname = str(meta.get("tname") or "unknown")
                        cmd = str(meta.get("cmd") or "")
                        open_tools[cid] = (dt, tname, cmd)
                        if not cur_step_tools:
                            cur_step_start = dt
                        cur_step_tools.append(tname)
                        scan = meta.get("exec")
                        if isinstance(scan, dict) and turn_prov == "maso":
                            exec_scans[cid] = scan
                            exec_started_at[cid] = dt
                            turn_exec_all.append(dict(scan, cid=cid, at=dt, tool=tname))
                        last_event_desc = f"tool_started:{tname}"

                    elif kind == "tool_call_completed":
                        cid = str(meta.get("cid") or "")
                        started = open_tools.pop(cid, None) if cid else None
                        tname = str(meta.get("tname") or (started[1] if started else "unknown"))
                        cmd = started[2] if started else str(meta.get("cmd") or "")
                        dur_ms = (
                            max(0, int((dt - started[0]).total_seconds() * 1000)) if started else 0
                        )
                        is_err = bool(meta.get("is_err"))
                        err_tail = str(meta.get("err_tail") or "") if is_err else ""

                        # MASO `exec`/`wait` still belong to the slow-command list, but their
                        # time is priced by the Code Mode detectors below, so they must not also
                        # feed the generic async-polling playbook.
                        maso_code_mode = turn_prov == "maso" and tname.lower() in {
                            "exec",
                            "wait",
                        }
                        if dur_ms >= 20000 and tname.lower() in _SHELL_TOOLS:
                            cat = _classify_slow_cmd(tname, cmd)
                            if cat == "polling / sleep / wait":
                                if maso_code_mode:
                                    # Code Mode polling is priced by the exec detectors below; a
                                    # second generic-polling total would double count it.
                                    cat = "maso code mode (exec/wait)"
                                else:
                                    act_sync_poll.add(turn_prov, dt, dur_ms)
                            sc = slow_by_cat[cat]
                            sc["calls"] += 1
                            sc["total_ms"] += dur_ms
                            if is_err:
                                sc["failed_calls"] += 1
                            sc["by_provider"][turn_prov] += 1
                            slow_calls.append(
                                _st.SlowCommandRecord(
                                    tab_id=tab_id,
                                    session_title=stitle,
                                    provider=turn_prov,
                                    turn_id=turn_id,
                                    tool=tname,
                                    category=cat,
                                    duration_ms=dur_ms,
                                    failed=is_err,
                                    cmd=cmd[:200] or f"{tname} (args omitted)",
                                )
                            )

                        if dur_ms >= 600000 and tname.lower() in _SUBAGENT_TOOLS:
                            act_task.add(turn_prov, started[0] if started else dt, dur_ms)
                            long_tasks.append(
                                {
                                    "tab_id": tab_id,
                                    "session_title": stitle,
                                    "provider": turn_prov,
                                    "turn_id": turn_id,
                                    "tool": tname,
                                    "duration_ms": dur_ms,
                                    "failed": is_err,
                                    "error": err_tail[:180],
                                    "cmd": cmd[:180],
                                }
                            )

                        if is_err:
                            # A single tail line loses the context that separates an embedded
                            # `python -c` quoting error from a JS syntax error, so classify the
                            # wider tail when the distiller captured one.
                            classify_text = err_tail
                            if str(meta.get("err_ctx") or ""):
                                classify_text = f"{err_tail}\n{meta['err_ctx']}"
                            cl_id, cl_lbl = _classify_failure(turn_prov, tname, cmd, classify_text)
                            cl = fail_clusters[cl_id]
                            cl["label"] = cl_lbl
                            cl["count"] += 1
                            cl["total_ms"] += dur_ms
                            cl["providers"][turn_prov] += 1
                            cl["tools"][tname] += 1
                            act_payload.add(turn_prov, dt, dur_ms)
                            _note_issue(dt)
                            if cl_id == "search_timeout":
                                act_search.add(turn_prov, dt, dur_ms)
                            elif cl_id in ("python_traceback", "path_or_cwd_missing"):
                                act_env.add(turn_prov, dt, dur_ms)
                            elif cl_id == "subagent_transport_fail":
                                act_task.add(turn_prov, dt, dur_ms)
                            if turn_prov == "maso" and cl_id in (
                                "maso_js_syntax",
                                "maso_exec_data_schema",
                                "maso_exec_embedded_python",
                            ):
                                # `cli_flag_guess` is a shell-tool typo on any provider and must
                                # not fire the MASO `exec` payload playbook.
                                act_exec_payload.add(turn_prov, dt, dur_ms)
                            if len(cl["examples"]) < 6:
                                cl["examples"].append(
                                    _st.FailureClusterExample(
                                        tab_id=tab_id,
                                        session_title=stitle,
                                        provider=turn_prov,
                                        turn_id=turn_id,
                                        tool=tname,
                                        duration_ms=dur_ms,
                                        cmd=cmd[:180],
                                        error=err_tail[:180],
                                    )
                                )

                        scan = exec_scans.pop(cid, None) if cid else None
                        if scan:
                            poll_label = str(scan.get("poll") or "")
                            if poll_label and (dur_ms >= 15000 or poll_label == "wait-cell"):
                                maso_exec_polling_calls += 1
                                maso_exec_polling_ms += dur_ms
                                act_exec_poll.add(turn_prov, dt, dur_ms)
                                exec_polling.append(
                                    _st.ExecPollingRecord(
                                        tab_id=tab_id,
                                        session_title=stitle,
                                        provider=turn_prov,
                                        turn_id=turn_id,
                                        tool=tname,
                                        pattern=poll_label,
                                        duration_ms=dur_ms,
                                        timed_out=is_err,
                                        cmd=str(scan.get("snippet") or cmd)[:200],
                                    )
                                )

                        if not open_tools and cur_step_tools and cur_step_start is not None:
                            tool_steps.append((cur_step_start, dt, list(cur_step_tools)))
                            cur_step_tools = []
                            cur_step_start = None
                        last_event_desc = f"tool_completed:{tname}{'(ERR)' if is_err else ''}"

                    elif kind == "error":
                        msg = str(meta.get("msg") or "").strip()
                        turn_err_msg = msg[:220]
                        low = msg.lower()
                        if "failed to deliver turn" in low:
                            sig, lbl = (
                                "delivery_failed",
                                "Hub → Provider Turn 投递失败",
                            )
                        elif (
                            "runtime was no longer available" in low
                            or "went silent" in low
                            # MASO drops the SSE stream without stopping the remote run; the Hub
                            # reports it as its own error, so it is a lost runtime, not an
                            # unattributed provider error.
                            or "stream disconnected" in low
                        ):
                            sig, lbl = (
                                "runtime_dropped",
                                "Provider Runtime 中断 / Stream 静默",
                            )
                        elif (
                            "keepalive" in low
                            or "network_error" in low
                            or "resource_exhausted" in low
                        ):
                            sig, lbl = (
                                "transport_or_capacity",
                                "HTTP/2 Keepalive 超时 / 服务端过载",
                            )
                        elif "quota" in low or "rate limit" in low or "429" in low:
                            sig, lbl = ("quota_or_rate", "配额用尽 / 限流 (429)")
                        else:
                            sig, lbl = ("other_provider_error", "其他 Provider 错误")
                        pe = provider_errors[sig]
                        pe["label"] = lbl
                        pe["count"] += 1
                        pe["providers"][turn_prov] += 1
                        if len(pe["examples"]) < 5:
                            pe["examples"].append(
                                {
                                    "tab_id": tab_id,
                                    "session_title": stitle,
                                    "provider": turn_prov,
                                    "turn_id": turn_id,
                                    "error": msg[:180],
                                }
                            )
                        last_event_desc = f"error:{sig}"
                        turn_error_msgs.append(msg[:180])
                        if _SYSTEM_INTERRUPT_RE.search(msg):
                            if not sys_cause:
                                sys_cause = msg[:160]
                            _note_issue(dt)
                        if sig in ("delivery_failed", "runtime_dropped", "transport_or_capacity"):
                            # Count the time already burned in this turn once per turn. `dur_ms`
                            # belongs to the tool-completion branch and is not bound here.
                            if not turn_delivery_seen:
                                turn_delivery_seen = True
                                act_delivery.add(
                                    turn_prov,
                                    dt,
                                    max(0, int((dt - t0).total_seconds() * 1000)),
                                )

                    elif kind == "turn_completed":
                        turn_status = str(meta.get("status") or "completed").lower()
                        try:
                            turn_prompt_tokens = int(meta.get("usage_input") or 0)
                            turn_prompt_cached = int(meta.get("usage_cached") or 0)
                        except (TypeError, ValueError):
                            turn_prompt_tokens = 0
                            turn_prompt_cached = 0
                        _usage_key = f"{tab_id}:{turn_prov}"
                        if turn_prompt_tokens > 0 and _usage_key not in first_turn_usage:
                            first_turn_usage[_usage_key] = (
                                turn_prompt_tokens,
                                turn_prompt_cached,
                                max(1, len(tool_steps) + 1),
                                t0,
                            )

                # --- MASO Code Mode `exec` decomposition (runs for every turn, not just long ones) ---
                if turn_prov == "maso" and turn_exec_all:
                    single_call = 0
                    batched = 0
                    unbatched_multi = 0
                    inner_serial = 0
                    polling = 0
                    for scan in turn_exec_all:
                        calls = int(scan.get("calls") or 0)
                        is_batched = bool(scan.get("batch"))
                        if scan.get("wait_cell"):
                            # `wait(cell_id=...)` polls a running cell; it is not a container and
                            # must not be priced as one single-call `exec` round-trip.
                            if scan.get("poll"):
                                polling += 1
                            continue
                        maso_exec_calls += 1
                        if is_batched:
                            batched += 1
                        elif calls == 1:
                            single_call += 1
                        elif calls > 1:
                            unbatched_multi += 1
                            inner_serial += calls
                        if scan.get("poll"):
                            polling += 1
                    maso_exec_single_call_steps += single_call
                    maso_exec_unbatched_inner += inner_serial
                    if single_call > 0:
                        # A fully batched Promise.all turn has no single-call exec: adding a
                        # zero-count observation used to advance `last_seen_at` on clean turns
                        # and mint `{provider: 0}` split entries.
                        act_serial_exec.add(
                            turn_prov,
                            t0,
                            single_call * MASO_EXEC_ROUND_TRIP_MS,
                            occurrences=single_call,
                        )
                    if single_call or inner_serial or polling:
                        maso_exec_patterns.append(
                            _st.MasoExecPatternRecord(
                                tab_id=tab_id,
                                session_title=stitle,
                                provider=turn_prov,
                                turn_id=turn_id,
                                exec_calls=len(turn_exec_all),
                                single_call_exec=single_call,
                                batched_exec=batched,
                                unbatched_multi_exec=unbatched_multi,
                                serial_inner_calls=inner_serial,
                                polling_exec=polling,
                                sample=str(turn_exec_all[0].get("snippet") or "")[:180],
                            )
                        )

                # Serial single-tool chains.
                #
                # A MASO `exec` container with at most one `tools.*` call and no `Promise.all`
                # costs exactly one LLM round-trip per tool, i.e. it *is* a one-tool step. It used
                # to be excluded outright, which hid every Code Mode serial chain and made MASO
                # look an order of magnitude better than it is. A batched (Promise.all) or
                # multi-call container is a genuine batch and stays excluded from the step count.
                exec_scan_by_at = {scan["at"]: scan for scan in turn_exec_all if scan.get("at")}

                def _is_atomic_single(step: Tuple[datetime, datetime, List[str]]) -> bool:
                    _start, _end, tl = step
                    if len(tl) != 1:
                        return False
                    if turn_prov != "maso" or tl[0].lower() != "exec":
                        return True
                    scan = exec_scan_by_at.get(_start)
                    if not scan:
                        return False
                    return int(scan.get("calls") or 0) <= 1 and not scan.get("batch")

                if len(tool_steps) >= 6:
                    atomic_flags = [_is_atomic_single(step) for step in tool_steps]
                    single_count = sum(1 for flag in atomic_flags if flag)
                    # A one-call `tools.*` container is priced by `batch-maso-exec-single-calls`.
                    # Counting it here as well double-booked the same LLM round-trip, which is why
                    # this entry used to rank above the (much larger) Code Mode saving and why its
                    # 24h hit count could exceed its own 7-day one.
                    code_mode_steps = sum(
                        1
                        for step, is_atomic in zip(tool_steps, atomic_flags)
                        if is_atomic
                        and turn_prov == "maso"
                        and len(step[2]) == 1
                        and step[2][0].lower() == "exec"
                    )
                    residual_steps = max(0, single_count - code_mode_steps)
                    inter_wait_ms = 0
                    serial_tools: Counter[str] = Counter()
                    for i in range(1, len(tool_steps)):
                        if atomic_flags[i - 1] and atomic_flags[i]:
                            gap = int(
                                (tool_steps[i][0] - tool_steps[i - 1][1]).total_seconds() * 1000
                            )
                            if 0 < gap <= 300000:
                                inter_wait_ms += gap
                            serial_tools[tool_steps[i][2][0]] += 1
                    # The inter-step wait is shared by every step in the chain, so the residual
                    # (non-Code-Mode) share is proportional to its step share.
                    residual_wait_ms = (
                        int(inter_wait_ms * residual_steps / single_count) if single_count else 0
                    )
                    if single_count >= 6 and inter_wait_ms >= 120000:
                        sp = serial_by_provider[turn_prov]
                        sp["turns"] += 1
                        sp["single_steps"] += single_count
                        sp["total_steps"] += len(tool_steps)
                        sp["inter_step_wait_ms"] += inter_wait_ms
                        serial_single_steps_total += single_count
                        serial_inter_wait_total += inter_wait_ms
                        serial_code_mode_steps += code_mode_steps
                        serial_residual_steps += residual_steps
                        serial_residual_wait_ms += residual_wait_ms
                        if residual_steps >= 2 and residual_wait_ms > 0:
                            priced_residual_steps += residual_steps
                            priced_residual_wait_ms += residual_wait_ms
                            act_serial.add(
                                turn_prov, t0, residual_wait_ms, occurrences=residual_steps
                            )
                        if t0 >= active_since:
                            active_24h_single_steps += residual_steps
                        _note_issue(t_end)
                        serial_turns.append(
                            _st.SerialChainTurnRecord(
                                tab_id=tab_id,
                                session_title=stitle,
                                provider=turn_prov,
                                turn_id=turn_id,
                                single_steps=single_count,
                                total_steps=len(tool_steps),
                                single_ratio=round(single_count / len(tool_steps), 3),
                                inter_step_wait_ms=inter_wait_ms,
                                code_mode_steps=code_mode_steps,
                                residual_steps=residual_steps,
                                residual_wait_ms=residual_wait_ms,
                                top_tools=[
                                    _st.SerialChainToolCount(tool=k, count=v)
                                    for k, v in serial_tools.most_common(3)
                                ],
                            )
                        )

                if (
                    turn_status in ("cancelled", "failed", "error", "timed_out", "timeout")
                    and turn_ms >= 10000
                ):
                    if open_tools:
                        ot_dt, ot_name, ot_cmd = next(iter(open_tools.values()))
                        ot_low = ot_name.lower()
                        if ot_low in _SUBAGENT_TOOLS:
                            bkt = "卡在长时 Subagent Task 中被中断/失败"
                        elif ot_low == "wait":
                            bkt = "卡在同步 wait 轮询中被取消"
                        elif ot_low in _SHELL_TOOLS:
                            bkt = "卡在 Shell/exec 命令执行中被取消"
                        else:
                            bkt = f"卡在 {ot_name} 工具执行中被取消"
                        detail = (
                            f"OPEN {ot_name} ({int((t_end - ot_dt).total_seconds())}s): "
                            f"{ot_cmd[:120]}"
                        )
                    elif turn_err_msg or last_event_desc.startswith("error:"):
                        bkt = "Provider 报错 / 断连导致失败"
                        detail = turn_err_msg[:160] or last_event_desc
                    elif last_event_desc.startswith("tool_completed:"):
                        bkt = "工具返回后在 LLM 思考/生成阶段被取消或改向"
                        detail = last_event_desc
                    else:
                        bkt = "LLM 首响应等待阶段被取消/失败"
                        detail = last_event_desc

                    cb = cancel_by_bucket[bkt]
                    cb["count"] += 1
                    cb["sunk_ms"] += turn_ms
                    cb["providers"][turn_prov] += 1
                    cancel_turns.append(
                        _st.CancelAutopsyTurnRecord(
                            tab_id=tab_id,
                            session_title=stitle,
                            provider=turn_prov,
                            turn_id=turn_id,
                            status=turn_status,
                            sunk_ms=turn_ms,
                            bucket=bkt,
                            detail=detail,
                        )
                    )

                # ------------------------------------------------------------------
                # Interrupted / never-closed turns.
                #
                # The cancel autopsy above only fires for turns that recorded an explicit
                # cancelled/failed status *and* held an open tool, so a turn lost to a Hub restart
                # (`:8173`/`:11004`), a dropped stream or a lost provider runtime stayed invisible.
                # `incomplete` is the status of a turn whose `turn_completed` never arrived at all.
                # ------------------------------------------------------------------
                if turn_ms > 0:
                    providers_seen[turn_prov or "unknown"] += 1
                if t0 >= active_since:
                    active_24h_turn_count += 1
                if turn_status != "completed":
                    noncompleted_sunk_ms += turn_ms
                    is_sys = bool(sys_cause)
                    orphan_cause = ""
                    if (
                        not is_sys
                        and not turn_error_msgs
                        and turn_status == "incomplete"
                        and t_end <= window_end_dt - _ORPHAN_GRACE
                    ):
                        # Neither `turn_completed` nor an error ever arrived and the stream has
                        # been silent past the grace window: a Hub/provider restart killed the
                        # turn. In-flight turns inside the grace window stay excluded.
                        orphan_cause = "stream ended without turn_completed or error"
                        is_sys = True
                    if is_sys:
                        interrupted_count += 1
                        interrupted_sunk_ms += turn_ms
                        if t0 >= active_since:
                            interrupted_24h_sunk_ms += turn_ms
                        act_interrupted.add(turn_prov, t0, turn_ms)
                        _note_issue(t_end)
                    if is_sys or turn_interrupted_from:
                        interrupted_turns.append(
                            _st.InterruptedTurnRecord(
                                tab_id=tab_id,
                                session_title=stitle,
                                provider=turn_prov,
                                turn_id=turn_id,
                                status=turn_status,
                                cause=sys_cause
                                or orphan_cause
                                or (
                                    "restart continuation of an interrupted turn"
                                    if turn_interrupted_from
                                    else "unknown"
                                ),
                                system_caused=is_sys,
                                sunk_ms=turn_ms,
                                restarts=len(turn_restart_ids),
                                started_at=_iso(t0),
                                last_at=_iso(t_end),
                                detail=(
                                    f"restart_of={turn_interrupted_from} "
                                    if turn_interrupted_from
                                    else ""
                                )
                                + (turn_error_msgs[-1][:140] if turn_error_msgs else ""),
                            )
                        )

                # ------------------------------------------------------------------
                # Provider-reported automatic retries: silent wall-clock with no visible progress.
                # ------------------------------------------------------------------
                if retry_open_at is not None:
                    retry_span_ms += max(0, int((t_end - retry_open_at).total_seconds() * 1000))
                    retry_open_at = None
                retry_span = retry_span_ms
                if retry_span > 0:
                    retry_span = min(retry_span, turn_ms or retry_span)
                    if retry_span > 0:
                        retry_stall_ms += retry_span
                        turn_retry_stall_by_provider[turn_prov] += retry_span
                        _note_issue(t_end)
                        if retry_span >= 60000:
                            act_retry.add(turn_prov, t0, retry_span)
                            retry_stalls.append(
                                _st.TurnRetryStallRecord(
                                    tab_id=tab_id,
                                    session_title=stitle,
                                    provider=turn_prov,
                                    turn_id=turn_id,
                                    stall_ms=retry_span,
                                    retries=turn_retry_count,
                                    started_at=_iso(t0),
                                    last_at=_iso(t_end),
                                    last_text=turn_retry_text[:160],
                                )
                            )

                # ------------------------------------------------------------------
                # Context pressure: the conversation hit its window and had to be condensed.
                # ------------------------------------------------------------------
                if turn_condense:
                    condense_events += turn_condense
                    act_context.add(turn_prov, t0, turn_condense * 20000, occurrences=turn_condense)
                    context_pressure.append(
                        _st.ContextPressureRecord(
                            tab_id=tab_id,
                            session_title=stitle,
                            provider=turn_prov,
                            turn_id=turn_id,
                            prompt_tokens=turn_prompt_tokens,
                            condense_events=turn_condense,
                            detail=f"context condensed {turn_condense}x",
                        )
                    )
                    _note_issue(t_end)
                # `usage.input` is the whole turn's cumulative input across every model step, so
                # comparing it with a single-request ceiling flagged almost every long turn. What
                # is observable is how much the turn re-sent, so that is what gets priced.
                if turn_prompt_tokens >= _CONTEXT_RERUN_TOKENS:
                    context_bloat_turns += 1
                    act_context.add(turn_prov, t0, occurrences=1)
                    if not turn_condense:
                        context_pressure.append(
                            _st.ContextPressureRecord(
                                tab_id=tab_id,
                                session_title=stitle,
                                provider=turn_prov,
                                turn_id=turn_id,
                                prompt_tokens=turn_prompt_tokens,
                                condense_events=0,
                                detail=(
                                    f"re-sent {turn_prompt_tokens:,} input tokens "
                                    f"({turn_prompt_tokens // _CONTEXT_TOKENS_WARN}x a "
                                    f"{_CONTEXT_TOKENS_WARN:,}-token window, cached "
                                    f"{turn_prompt_cached:,})"
                                ),
                            )
                        )

                # ------------------------------------------------------------------
                # Turn-1 fixed injection: price the payload every later turn inherits.
                # ------------------------------------------------------------------
                # The fixed part of a session's injection is best measured by the largest
                # `turn_started.summary` it repeats: scheduled runs re-inject the same prompt on
                # every turn, so the first visible turn inside the window is not representative.
                session_key = f"{tab_id}:{turn_prov}"
                session_first_at.setdefault(session_key, t0)
                prev = session_injection.get(session_key)
                if turn_summary_chars and (prev is None or turn_summary_chars > prev.prompt_chars):
                    # Accounting happens once per session after the turn loop: the injected
                    # preamble is fixed, so a prompt that crosses the warn threshold on three
                    # turns used to book three occurrences of the same payload.
                    session_injection[session_key] = _st.FirstTurnInjectionRecord(
                        tab_id=tab_id,
                        session_title=stitle,
                        provider=turn_prov,
                        prompt_chars=turn_summary_chars,
                        prompt_tokens=turn_prompt_tokens,
                        attachments=turn_attachments,
                        origin=turn_meta_origin or "unknown",
                        detail=(
                            f"单轮注入 {turn_summary_chars:,} 字符"
                            + (
                                f" / prompt {turn_prompt_tokens:,} tokens"
                                if turn_prompt_tokens
                                else ""
                            )
                            + (
                                "（定时任务每轮重复注入同一段固定 prompt）"
                                if (turn_meta_origin or "") == "scheduled_task"
                                else ""
                            )
                        ),
                    )

        # ------------------------------------------------------------------
        # Turn-1 fixed injection, priced once per session.
        # ------------------------------------------------------------------
        injected: List[_st.FirstTurnInjectionRecord] = []
        for _skey, _rec in session_injection.items():
            _usage = first_turn_usage.get(_skey)
            _uncached = _per_step = _steps = 0
            _first_at: Optional[datetime] = None
            if _usage is not None:
                _in, _cached, _steps, _first_at = _usage
                _uncached = max(0, _in - _cached)
                _per_step = _uncached // max(1, _steps)
            _char_signal = _rec.prompt_chars >= _FIRST_TURN_CHARS_WARN
            _token_signal = _per_step >= _FIRST_TURN_UNCACHED_PER_STEP_WARN
            if not (_char_signal or _token_signal):
                continue
            _impact = 0
            if _char_signal:
                # ~4 chars/token of avoidable prefill per turn at the documented estimate.
                _impact = max(_impact, int(_rec.prompt_chars / 4 / 40 * 1000))
            if _token_signal:
                # Uncached input is exactly the prefill work the provider redoes every turn.
                _impact = max(_impact, int(_uncached / _PREFILL_TOKENS_PER_MS))
            _first_at = session_first_at.get(_skey) or _first_at
            act_injection.add(_rec.provider, _first_at or window_end_dt, _impact, occurrences=1)
            _detail = _rec.detail
            if _token_signal and _usage is not None:
                _detail = (
                    f"Turn-1 每步未命中缓存输入 {_per_step:,} tokens"
                    f"（{_steps} 步共 {_uncached:,} uncached / {_usage[0]:,} input）"
                    + (f"；{_detail}" if _detail else "")
                )
            injected.append(
                _rec.model_copy(
                    update={
                        "prompt_tokens": _usage[0] if _usage else _rec.prompt_tokens,
                        "uncached_input_tokens": _uncached,
                        "uncached_per_step": _per_step,
                        "steps": _steps,
                        "basis": (
                            "prompt_chars+uncached_input"
                            if (_char_signal and _token_signal)
                            else ("uncached_input" if _token_signal else "prompt_chars")
                        ),
                        "detail": _detail[:400],
                    }
                )
            )
        session_injection = {f"{r.tab_id}:{r.provider}": r for r in injected}

        # Queue stalls and liveness attention come from Hub-side documents/events, so they are
        # collected while the read-only connection is still open.
        queue_actionable_ms = 0
        window_start_utc: Optional[datetime] = None
        if start_d is not None:
            window_start_utc = datetime(
                start_d.year, start_d.month, start_d.day, tzinfo=target_tz
            ).astimezone(timezone.utc)
        (
            queue_stalls,
            queue_stall_count,
            queue_stall_ms,
            queue_waiting_count,
            queue_waiting_ms,
        ) = _collect_queue_stalls(
            db,
            window_start=window_start_utc,
            window_end=window_end_dt,
        )
        (
            liveness_count,
            _liveness_tasks,
            liveness_stamps,
            liveness_records,
        ) = _count_liveness_attention(db, window_start=window_start_utc, window_end=window_end_dt)
        for rec in queue_stalls:
            at = _parse_inbox_ts(rec.started_at)
            if rec.blocks_queue:
                actionable = min(rec.stall_ms, _QUEUE_ACTIONABLE_CAP_MS)
                queue_actionable_ms += actionable
                act_queue.add("hub", at or window_end_dt, actionable)
            else:
                # A scheduled run that ended `uncertain` does not own the tab FIFO, so it is
                # counted for visibility without claiming head-of-line impact.
                act_queue.add("hub", at or window_end_dt, 0, occurrences=1)
        for stamp in liveness_stamps:
            act_queue.add("hub", stamp, 0, occurrences=1)

    slow_calls.sort(key=lambda x: -x.duration_ms)
    serial_turns.sort(key=lambda x: -x.inter_step_wait_ms)
    cancel_turns.sort(key=lambda x: -x.sunk_ms)
    long_tasks.sort(key=lambda x: -int(x["duration_ms"]))
    interrupted_turns.sort(key=lambda x: -x.sunk_ms)
    retry_stalls.sort(key=lambda x: -x.stall_ms)
    context_pressure.sort(key=lambda x: (-x.condense_events, -x.prompt_tokens))

    slow_cat_list = sorted(
        [
            _st.SlowCommandCategorySummary(
                category=cat,
                calls=v["calls"],
                failed_calls=v["failed_calls"],
                total_ms=v["total_ms"],
                by_provider=dict(v["by_provider"]),
            )
            for cat, v in slow_by_cat.items()
        ],
        key=lambda x: -x.total_ms,
    )

    fail_cluster_list = sorted(
        [
            _st.FailureClusterRecord(
                cluster_id=cid,
                label=v["label"],
                count=v["count"],
                total_ms=v["total_ms"],
                providers=dict(v["providers"]),
                tools=dict(v["tools"]),
                examples=v["examples"],
            )
            for cid, v in fail_clusters.items()
        ],
        key=lambda x: (-x.total_ms, -x.count),
    )

    cancel_bucket_list = sorted(
        [
            _st.CancelAutopsyBucket(
                bucket=bkt,
                count=v["count"],
                sunk_ms=v["sunk_ms"],
                providers=dict(v["providers"]),
            )
            for bkt, v in cancel_by_bucket.items()
        ],
        key=lambda x: -x.sunk_ms,
    )

    provider_error_list = sorted(
        [
            _st.ProviderErrorCluster(
                sig=sig,
                label=v["label"],
                count=v["count"],
                providers=dict(v["providers"]),
                examples=v["examples"],
            )
            for sig, v in provider_errors.items()
        ],
        key=lambda x: -x.count,
    )

    # KPI snapshot across the 7 quick-win categories
    total_serial_steps = serial_single_steps_total
    total_serial_wait_ms = serial_inter_wait_total
    poll_entry = slow_by_cat.get("polling / sleep / wait")
    poll_calls = int(poll_entry["calls"]) if poll_entry else 0
    poll_ms = int(poll_entry["total_ms"]) if poll_entry else 0
    task_cancel_ms = sum(x.sunk_ms for x in cancel_turns if "Subagent Task" in x.bucket)
    task_fail_cl = fail_clusters.get("subagent_transport_fail")
    task_sunk_ms = max(task_cancel_ms, int(task_fail_cl["total_ms"]) if task_fail_cl else 0)
    deliv_err = provider_errors.get("delivery_failed")
    drop_err = provider_errors.get("runtime_dropped")
    rel_cnt = (int(deliv_err["count"]) if deliv_err else 0) + (
        int(drop_err["count"]) if drop_err else 0
    )
    py_cl = fail_clusters.get("python_traceback")
    path_cl = fail_clusters.get("path_or_cwd_missing")
    env_err_cnt = (int(py_cl["count"]) if py_cl else 0) + (int(path_cl["count"]) if path_cl else 0)
    env_err_ms = (int(py_cl["total_ms"]) if py_cl else 0) + (
        int(path_cl["total_ms"]) if path_cl else 0
    )
    st_cl = fail_clusters.get("search_timeout")
    search_timeout_cnt = int(st_cl["count"]) if st_cl else 0
    js_cl = fail_clusters.get("maso_js_syntax")
    maso_js_cnt = int(js_cl["count"]) if js_cl else 0
    # Evidence for the payload playbook must also cover schema drift / embedded python / guessed
    # CLI flags, otherwise a window with payload errors but no JS SyntaxError renders zero
    # examples (and previously crashed on a None cluster).
    exec_payload_examples: List[Any] = []
    for _cid in ("maso_js_syntax", "maso_exec_data_schema", "maso_exec_embedded_python"):
        _cl = fail_clusters.get(_cid)
        if _cl:
            exec_payload_examples.extend(_cl.get("examples") or [])
    exec_payload_examples = exec_payload_examples[:5]
    exec_payload_err_cnt = sum(
        int(fail_clusters[cid]["count"])
        for cid in ("maso_js_syntax", "maso_exec_data_schema", "maso_exec_embedded_python")
        if cid in fail_clusters
    )
    # `session_injection` already holds only the sessions that tripped a signal (repeated prompt or
    # Turn-1 uncached input), so the list is the qualifying set rather than a second char filter.
    first_turn_all = sorted(
        session_injection.values(), key=lambda r: -max(r.prompt_chars, r.uncached_per_step)
    )
    first_turn_injection = first_turn_all
    first_turn_chars = [rec.prompt_chars for rec in first_turn_all if rec.prompt_chars]
    first_turn_p90 = 0
    first_turn_max = 0
    if first_turn_chars:
        ordered = sorted(first_turn_chars)
        first_turn_p90 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]
        first_turn_max = ordered[-1]

    recency = _st.TimingRecencySummary(
        window_end=_iso(window_end_dt),
        active_24h_start=_iso(active_since),
        active_24h_turns=active_24h_turn_count,
        active_24h_errors=act_payload.active_24h_count + act_interrupted.active_24h_count,
        active_24h_sunk_ms=interrupted_24h_sunk_ms + act_retry.active_24h_impact_ms,
        active_24h_single_steps=active_24h_single_steps,
        latest_issue_at=_iso(latest_issue_at),
        note=(
            "active_24h_* counts only observations at or after window_end-24h; window totals "
            "stay unchanged so the statistical basis is not distorted."
        ),
    )

    kpis = _st.ForensicKpiSnapshot(
        serial_single_steps=total_serial_steps,
        serial_inter_step_wait_ms=total_serial_wait_ms,
        serial_code_mode_steps=serial_code_mode_steps,
        serial_residual_steps=serial_residual_steps,
        serial_residual_inter_step_wait_ms=serial_residual_wait_ms,
        sync_polling_calls=poll_calls,
        sync_polling_ms=poll_ms,
        subagent_task_sunk_ms=task_sunk_ms,
        provider_delivery_failures=rel_cnt,
        env_path_errors=env_err_cnt,
        search_timeouts=search_timeout_cnt,
        maso_js_syntax_errors=maso_js_cnt,
        maso_exec_calls=maso_exec_calls,
        maso_exec_single_call_steps=maso_exec_single_call_steps,
        maso_exec_unbatched_inner_calls=maso_exec_unbatched_inner,
        maso_exec_polling_calls=maso_exec_polling_calls,
        maso_exec_polling_ms=maso_exec_polling_ms,
        maso_exec_payload_errors=exec_payload_err_cnt,
        interrupted_turn_count=interrupted_count,
        interrupted_turn_sunk_ms=interrupted_sunk_ms,
        noncompleted_turn_sunk_ms=noncompleted_sunk_ms,
        provider_retry_stall_ms=retry_stall_ms,
        queue_stall_count=queue_stall_count,
        queue_stall_ms=queue_stall_ms,
        queue_waiting_count=queue_waiting_count,
        queue_waiting_ms=queue_waiting_ms,
        liveness_attention_events=liveness_count,
        first_turn_sessions=len(first_turn_all),
        first_turn_prompt_chars_p90=first_turn_p90,
        first_turn_prompt_chars_max=first_turn_max,
        first_turn_token_sessions=sum(1 for r in first_turn_all if r.uncached_per_step > 0),
        first_turn_uncached_per_step_max=max(
            (r.uncached_per_step for r in first_turn_all), default=0
        ),
        context_condensing_events=condense_events,
        context_bloat_turns=context_bloat_turns,
        active_24h_sunk_ms=recency.active_24h_sunk_ms,
        active_24h_single_steps=active_24h_single_steps,
    )

    playbooks = build_playbooks(
        PlaybookInputs(
            cancel_turns=cancel_turns,
            condense_events=condense_events,
            context_bloat_turns=context_bloat_turns,
            context_pressure=context_pressure,
            deliv_err=deliv_err,
            drop_err=drop_err,
            env_err_cnt=env_err_cnt,
            env_err_ms=env_err_ms,
            exec_payload_err_cnt=exec_payload_err_cnt,
            exec_payload_examples=exec_payload_examples,
            exec_polling=exec_polling,
            fail_clusters=fail_clusters,
            first_turn_injection=first_turn_injection,
            first_turn_max=first_turn_max,
            first_turn_p90=first_turn_p90,
            interrupted_count=interrupted_count,
            interrupted_sunk_ms=interrupted_sunk_ms,
            interrupted_turns=interrupted_turns,
            liveness_count=liveness_count,
            long_tasks=long_tasks,
            maso_exec_calls=maso_exec_calls,
            maso_exec_patterns=maso_exec_patterns,
            maso_exec_polling_calls=maso_exec_polling_calls,
            maso_exec_polling_ms=maso_exec_polling_ms,
            maso_exec_single_call_steps=maso_exec_single_call_steps,
            maso_exec_unbatched_inner=maso_exec_unbatched_inner,
            maso_js_cnt=maso_js_cnt,
            noncompleted_sunk_ms=noncompleted_sunk_ms,
            path_cl=path_cl,
            poll_calls=poll_calls,
            poll_ms=poll_ms,
            py_cl=py_cl,
            queue_stall_count=queue_stall_count,
            queue_stall_ms=queue_stall_ms,
            queue_actionable_ms=queue_actionable_ms,
            queue_stalls=queue_stalls,
            queue_waiting_count=queue_waiting_count,
            queue_waiting_ms=queue_waiting_ms,
            rel_cnt=rel_cnt,
            retry_stall_ms=retry_stall_ms,
            retry_stalls=retry_stalls,
            search_timeout_cnt=search_timeout_cnt,
            serial_by_provider=serial_by_provider,
            serial_turns=serial_turns,
            slow_calls=slow_calls,
            st_cl=st_cl,
            task_sunk_ms=task_sunk_ms,
            serial_single_steps_total=total_serial_steps,
            serial_inter_wait_total=total_serial_wait_ms,
            serial_code_mode_steps=serial_code_mode_steps,
            serial_residual_steps=priced_residual_steps,
            serial_residual_wait_ms=priced_residual_wait_ms,
            turn_retry_stall_by_provider=turn_retry_stall_by_provider,
        )
    )

    # Link recency accounting to the playbooks it belongs to, then rank active-first so a
    # long-fixed problem cannot bury a new failure inside the same 7-day window.
    _activity_by_playbook = {
        "batch-serial-tool-steps": act_serial,
        "batch-maso-exec-single-calls": act_serial_exec,
        "replace-sync-polling-with-async": act_sync_poll,
        "replace-maso-exec-polling": act_exec_poll,
        "split-monolithic-subagent-tasks": act_task,
        "harden-provider-delivery-and-watchdog": act_delivery,
        "recover-interrupted-turns": act_interrupted,
        "surface-provider-retry-stalls": act_retry,
        "unblock-inbox-head-of-line": act_queue,
        "trim-first-turn-injection": act_injection,
        "control-context-growth": act_context,
        "add-rgignore-cursorignore": act_search,
        "preflight-venv-and-cwd": act_env,
        "fix-maso-exec-data-payloads": act_exec_payload,
    }
    rank_playbooks(playbooks, _activity_by_playbook)

    recency.active_playbooks = [pb.id for pb in playbooks if pb.active_24h_occurrences > 0]
    recency.stale_playbooks = [pb.id for pb in playbooks if pb.active_24h_occurrences == 0]

    return _st.TimingInsightsReport(
        generated_at=now_iso,
        window=norm_range,
        start_date=start_d.isoformat() if start_d else None,
        end_date=end_d.isoformat() if end_d else None,
        timezone=tz_label,
        provider=prov_filter or None,
        include_automated=include_automated,
        sessions_scanned=len(capped_streams),
        turns_scanned=turns_scanned,
        total_estimated_save_ms=sum(p.estimated_save_ms for p in playbooks),
        kpis=kpis,
        playbooks=playbooks,
        slow_command_categories=slow_cat_list,
        slow_commands=slow_calls[:30],
        failure_clusters=fail_cluster_list[:15],
        serial_chains_by_provider=dict(serial_by_provider),
        serial_chains=serial_turns[:25],
        cancel_autopsy_buckets=cancel_bucket_list,
        cancel_autopsy_turns=cancel_turns[:25],
        provider_errors=provider_error_list,
        recency=recency,
        maso_exec_patterns=sorted(
            maso_exec_patterns, key=lambda r: (-r.single_call_exec, -r.serial_inner_calls)
        )[:25],
        exec_polling=exec_polling[:20],
        interrupted_turns=interrupted_turns[:25],
        turn_retry_stalls=retry_stalls[:25],
        queue_stalls=queue_stalls[:20],
        liveness_attention=liveness_records[:20],
        first_turn_injection=first_turn_injection[:20],
        context_pressure=context_pressure[:20],
        providers_scanned=sorted(providers_seen),
    )


async def read_forensic_insights(**kwargs: Any) -> _st.TimingInsightsReport:
    """Async wrapper for FastAPI routes."""
    return await asyncio.to_thread(analyze_forensic_insights_sync, **kwargs)


from .session_timing_stats import (  # noqa: E402
    compare_timing_windows_sync,
    read_timing_comparison,
    render_comparison_markdown,
    render_insights_markdown,
)

__all__ = [
    "analyze_forensic_insights_sync",
    "compare_timing_windows_sync",
    "read_forensic_insights",
    "read_timing_comparison",
    "render_comparison_markdown",
    "render_insights_markdown",
]
