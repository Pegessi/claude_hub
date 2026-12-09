"""Read-only Agent execution timing and system bottleneck analysis service."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..models.schema_domains import session_timing as _st
from .session_timing_diagnosis import (
    compute_cache_correlation,
    compute_latency_stats,
    compute_phase_shares,
    diagnose_bottlenecks_and_recommendations,
)
from .session_timing_parser import (
    _DEFAULT_IDLE_THRESHOLD_S,
    _STREAM_PARSED_CACHE,
    _aggregate_origins,
    _aggregate_tools,
    _as_dict,
    _build_data_quality,
    _find_stream_row,
    _load_hub_meta,
    _load_parsed_stream_from_jsonl,
    _load_parsed_stream_from_sqlite,
    _open_db,
    _ParsedStream,
    _resolve_active_state_root,
    _resolve_session_metadata,
    _sum_phases,
    _ToolSample,
    classify_tool_category,
    resolve_turn_origin_from_event,
)
from .token_usage_helpers import (
    _parse_iso_dt,
    _session_id_from_stream_name,
    normalize_time_range,
    resolve_reference_today,
    resolve_usage_timezone,
)

__all__ = [
    "_STREAM_PARSED_CACHE",
    "analyze_session_timing_sync",
    "analyze_task_timing_sync",
    "analyze_timing_overview_sync",
    "classify_tool_category",
    "read_session_timing",
    "read_task_timing",
    "read_timing_overview",
]


def analyze_session_timing_sync(
    session_or_tab_id: str,
    *,
    idle_threshold_seconds: int = _DEFAULT_IDLE_THRESHOLD_S,
    include_children: bool = True,
    db_path: Optional[Path] = None,
) -> _st.SessionTimingReport:
    """Compute a complete timing & bottleneck report for one session or tab."""
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with _open_db(db_path) as (db, db_key):
        meta = _load_hub_meta(db, explicit_db_path=db_path is not None)
        parsed: Optional[_ParsedStream] = None
        if db is not None:
            row = _find_stream_row(db, session_or_tab_id)
            if row is not None:
                sid, sname, gen, zdict = row
                cand_tab = (
                    _session_id_from_stream_name(sname)[len("terminal-tab-") :]
                    if _session_id_from_stream_name(sname).startswith("terminal-tab-")
                    else session_or_tab_id
                )
                steer_ids: Set[str] = set()
                for g in meta.goals_by_tab.get(cand_tab, []):
                    for tid in g.get("review_steer_turn_ids") or []:
                        if isinstance(tid, str):
                            steer_ids.add(tid)
                parsed = _load_parsed_stream_from_sqlite(
                    db,
                    db_key,
                    sid,
                    sname,
                    gen,
                    zdict,
                    idle_threshold_seconds=idle_threshold_seconds,
                    goal_review_steer_ids=steer_ids or None,
                )

        if parsed is None and db_path is None:
            # Fallback to legacy JSONL under active state root
            s_root = _resolve_active_state_root()
            for ws_dir in s_root.iterdir() if s_root.is_dir() else []:
                s_dir = ws_dir / "agent_streams"
                if not s_dir.is_dir():
                    continue
                for cand in (
                    f"{session_or_tab_id}.jsonl",
                    f"terminal-tab-{session_or_tab_id}.jsonl",
                ):
                    jf = s_dir / cand
                    if jf.is_file():
                        parsed = _load_parsed_stream_from_jsonl(
                            jf, idle_threshold_seconds=idle_threshold_seconds
                        )
                        break
                if parsed is not None:
                    break

        if parsed is None:
            raise KeyError(f"Session or tab stream not found: {session_or_tab_id}")

        tab_id = parsed.tab_id
        title, surface, workspace_id, workspace_name, archived = _resolve_session_metadata(
            parsed.session_id, tab_id, parsed.provider, meta
        )

        # Child subagents (native subthreads + Hub child tabs)
        child_summaries: List[_st.SubagentTimingSummary] = []
        for sub_id, (s_prov, s_wall, s_errs) in parsed.native_subthreads.items():
            child_summaries.append(
                _st.SubagentTimingSummary(
                    id=sub_id,
                    kind="native_subthread",
                    label=f"native:{sub_id[:16]}",
                    provider=s_prov,
                    turns=1,
                    agent_active_ms=s_wall,
                    error_count=s_errs,
                )
            )

        if include_children and db is not None and tab_id:
            for child_tid in meta.child_tabs_by_parent.get(tab_id, []):
                crow = _find_stream_row(db, child_tid)
                if crow is None:
                    continue
                csid, csname, cgen, czdict = crow
                cparsed = _load_parsed_stream_from_sqlite(
                    db,
                    db_key,
                    csid,
                    csname,
                    cgen,
                    czdict,
                    idle_threshold_seconds=idle_threshold_seconds,
                )
                cph = _sum_phases([t.phases for t in cparsed.turns])
                csa = meta.subagents_by_tab.get(child_tid) or {}
                ctab = meta.tabs.get(child_tid) or {}
                cmodels = sorted({t.model for t in cparsed.turns if t.model})
                child_summaries.append(
                    _st.SubagentTimingSummary(
                        id=str(csa.get("id") or child_tid),
                        kind="hub_subagent",
                        label=str(csa.get("name") or ctab.get("name") or child_tid),
                        provider=cparsed.provider,
                        model=cmodels[0] if cmodels else csa.get("model"),
                        status=str(csa.get("status") or ""),
                        tab_id=child_tid,
                        turns=len(cparsed.turns),
                        agent_active_ms=cph.agent_active_ms,
                        llm_total_ms=cph.llm_total_ms,
                        tool_total_ms=cph.tool_total_ms,
                        rework_agent_ms=cph.rework_agent_ms,
                        error_count=sum(t.error_count for t in cparsed.turns),
                    )
                )
        child_summaries.sort(key=lambda c: -c.agent_active_ms)

        # Goal runs linked to tab
        goal_summaries: List[_st.GoalTimingSummary] = []
        if tab_id:
            for g in meta.goals_by_tab.get(tab_id, []):
                g_start = _parse_iso_dt(g.get("created_at"))
                g_end = _parse_iso_dt(g.get("completed_at") or g.get("updated_at"))
                g_wall = (
                    max(0, int(round((g_end - g_start).total_seconds() * 1000)))
                    if g_start and g_end
                    else None
                )
                hist = g.get("strict_review_history")
                rounds = g.get("strict_review_rounds")
                if isinstance(hist, list) and hist:
                    round_cnt = len(hist)
                elif isinstance(rounds, int):
                    round_cnt = max(0, rounds)
                elif isinstance(rounds, list):
                    round_cnt = len(rounds)
                else:
                    round_cnt = 0
                steer_list = g.get("review_steer_turn_ids")
                goal_summaries.append(
                    _st.GoalTimingSummary(
                        goal_id=str(g.get("id") or ""),
                        status=str(g.get("status") or "unknown"),
                        execution_owner=str(g.get("execution_owner") or "hub_managed"),
                        turns_completed=int(g.get("turns_completed") or 0),
                        strict_review=bool(g.get("strict_review", False)),
                        strict_review_rounds=round_cnt,
                        review_steer_turns=len(steer_list) if isinstance(steer_list, list) else 0,
                        signal_recovery_attempts=int(g.get("signal_recovery_attempts") or 0),
                        wall_ms=g_wall,
                    )
                )

        turns = parsed.turns
        phases = _sum_phases([t.phases for t in turns])
        shares = compute_phase_shares(phases)
        models = sorted({t.model for t in turns if t.model})

        completed_turns = sum(1 for t in turns if t.status == "completed")
        failed_turns = sum(1 for t in turns if t.status == "failed")
        cancelled_turns = sum(1 for t in turns if t.status == "cancelled")
        rework_turns = sum(1 for t in turns if t.is_rework)
        rework_rate = (
            round(phases.rework_agent_ms / phases.agent_active_ms, 4)
            if phases.agent_active_ms > 0
            else 0.0
        )

        ttft_stats = compute_latency_stats([t.ttft_ms for t in turns if t.ttft_ms is not None])
        turn_dur_stats = compute_latency_stats([t.phases.agent_active_ms for t in turns])
        flat_step_waits = [w for t in turns for w in parsed.step_waits_by_turn.get(t.turn_id, ())]
        flat_tool_samples = [
            s for t in turns for s in parsed.tool_samples_by_turn.get(t.turn_id, ())
        ]
        step_wait_stats = compute_latency_stats(flat_step_waits)
        tool_lat_stats = compute_latency_stats(
            [s.duration_ms for s in flat_tool_samples if s.category != "approval"]
        )
        active_gaps = [
            t.gap_from_prev_turn_ms
            for t in turns
            if t.gap_from_prev_turn_ms is not None
            and t.gap_kind in ("active_inter_turn", "quick_steer")
        ]
        idle_boundaries = sum(1 for t in turns if t.gap_kind == "idle_boundary")

        total_llm_steps = sum(t.llm_steps for t in turns)
        total_tool_calls = sum(t.tool_calls for t in turns)
        total_tool_failed = sum(t.tool_failed_calls for t in turns)
        tool_par = (
            round(phases.tool_cumulative_ms / phases.tool_total_ms, 2)
            if phases.tool_total_ms > 0 and phases.tool_cumulative_ms > 0
            else 1.0
        )
        avg_tools_step = (
            round(total_tool_calls / total_llm_steps, 2) if total_llm_steps > 0 else 0.0
        )
        total_condense = sum(t.condense_count for t in turns)
        total_reconnects = sum(t.reconnect_attempts for t in turns)
        total_errors = sum(t.error_count for t in turns)
        total_approvals = sum(t.approval_count for t in turns)

        cache_corr = compute_cache_correlation(turns)
        top_tools = _aggregate_tools(
            flat_tool_samples,
            total_tool_ms=phases.tool_total_ms,
            total_agent_ms=phases.agent_active_ms,
        )
        bottlenecks, recommendations = diagnose_bottlenecks_and_recommendations(
            phases=phases,
            turns=turns,
            top_tools=top_tools,
            cache_correlation=cache_corr,
            total_llm_steps=total_llm_steps,
            total_tool_calls=total_tool_calls,
            total_tool_failed_calls=total_tool_failed,
            total_condense_count=total_condense,
            total_reconnect_attempts=total_reconnects,
            total_error_count=total_errors,
        )

        cal_span = (
            max(
                0, int(round((parsed.last_event_at - parsed.first_event_at).total_seconds() * 1000))
            )
            if parsed.first_event_at and parsed.last_event_at
            else 0
        )

        return _st.SessionTimingReport(
            generated_at=now_iso,
            session_id=parsed.session_id,
            tab_id=tab_id,
            title=title,
            provider=parsed.provider,
            models=models,
            surface=surface,
            workspace_id=workspace_id,
            workspace_name=workspace_name,
            archived=archived,
            idle_threshold_seconds=idle_threshold_seconds,
            first_event_at=(
                parsed.first_event_at.isoformat().replace("+00:00", "Z")
                if parsed.first_event_at
                else None
            ),
            last_event_at=(
                parsed.last_event_at.isoformat().replace("+00:00", "Z")
                if parsed.last_event_at
                else None
            ),
            calendar_span_ms=cal_span,
            turns_total=len(turns),
            completed_turns=completed_turns,
            failed_turns=failed_turns,
            cancelled_turns=cancelled_turns,
            rework_turns=rework_turns,
            rework_rate=rework_rate,
            phases=phases,
            phase_shares=shares,
            ttft=ttft_stats,
            turn_duration=turn_dur_stats,
            llm_step_wait=step_wait_stats,
            tool_call_latency=tool_lat_stats,
            inter_turn_active_gap=compute_latency_stats(active_gaps),
            idle_boundaries_count=idle_boundaries,
            total_llm_steps=total_llm_steps,
            total_tool_calls=total_tool_calls,
            total_tool_failed_calls=total_tool_failed,
            tool_parallelism=tool_par,
            avg_tools_per_llm_step=avg_tools_step,
            total_condense_count=total_condense,
            total_reconnect_attempts=total_reconnects,
            total_error_count=total_errors,
            total_approval_count=total_approvals,
            cache_correlation=cache_corr,
            top_tools=top_tools,
            by_origin=_aggregate_origins(turns),
            child_subagents=child_summaries,
            child_subagent_total_ms=sum(c.agent_active_ms for c in child_summaries),
            goal_runs=goal_summaries,
            turns=turns,
            bottlenecks=bottlenecks,
            recommendations=recommendations,
            data_quality=_build_data_quality([parsed], [parsed.provider]),
        )


def _window_bounds(
    time_range: _st.TimingTimeRange,
    target_tz: tzinfo,
    as_of_date: Optional[str],
) -> Tuple[Optional[date], Optional[date]]:
    today = resolve_reference_today(target_tz, as_of_date)
    if time_range == "today":
        return today, today
    if time_range == "7d":
        return today - timedelta(days=6), today
    if time_range == "30d":
        return today - timedelta(days=29), today
    return None, None


def analyze_timing_overview_sync(
    *,
    time_range: Optional[str] = "7d",
    workspace_id: Optional[str] = None,
    provider: Optional[str] = None,
    origin: Optional[str] = None,
    include_archived: bool = True,
    include_automated: bool = False,
    idle_threshold_seconds: int = _DEFAULT_IDLE_THRESHOLD_S,
    max_sessions: int = 200,
    tz: Optional[str] = None,
    utc_offset_minutes: Optional[int] = None,
    as_of_date: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> _st.TimingOverviewReport:
    """Aggregate Agent execution timing and bottlenecks across sessions in a time window."""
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

    # Convert start_d to conservative UTC cutoff for fast index pruning
    prune_cutoff_utc: Optional[datetime] = None
    if start_d is not None:
        prune_cutoff_utc = datetime(
            start_d.year, start_d.month, start_d.day, tzinfo=target_tz
        ).astimezone(timezone.utc) - timedelta(hours=1)
    prov_norm = provider.strip().lower() if provider else None
    orig_norm = origin.strip().lower() if origin else None

    parsed_streams: List[_ParsedStream] = []
    total_matched_streams = 0

    with _open_db(db_path) as (db, db_key):
        meta = _load_hub_meta(db, explicit_db_path=db_path is not None)
        subagent_tab_ids: Set[str] = {
            cid for children in meta.child_tabs_by_parent.values() for cid in children
        }
        if db is not None:
            from .session_timing_rollup import (
                StreamIndexEntry,
                load_stream_index_fast,
                open_rollup_db,
            )

            with open_rollup_db(db_key) as rollup_db:
                index_entries = load_stream_index_fast(
                    db,
                    rollup_db,
                    only_terminal_tabs=False,
                    resolve_turn_origin_fn=resolve_turn_origin_from_event,
                )
                candidates: List[Tuple[datetime, StreamIndexEntry, Optional[str]]] = []
                for entry in index_entries:
                    if not entry.has_turn_events:
                        continue
                    sess_id = _session_id_from_stream_name(entry.stream_name)
                    cand_tab = (
                        sess_id[len("terminal-tab-") :]
                        if sess_id.startswith("terminal-tab-")
                        else None
                    )
                    tab_rec = meta.tabs.get(cand_tab) if cand_tab else None
                    _, surface, ws_id, _, archived = _resolve_session_metadata(
                        sess_id, cand_tab, "", meta
                    )
                    if not include_archived and archived:
                        continue
                    if workspace_id and ws_id != workspace_id:
                        continue
                    if not include_automated:
                        if (
                            surface in ("subagent_chat", "workspace_session")
                            or (cand_tab and cand_tab in subagent_tab_ids)
                            or (cand_tab and cand_tab in meta.subagents_by_tab)
                            or (
                                tab_rec is not None
                                and tab_rec.get("session_kind") in ("goal", "workspace", "subagent")
                            )
                        ):
                            continue

                    ev_dt = _parse_iso_dt(entry.last_created_at)
                    if ev_dt is None:
                        continue
                    if prune_cutoff_utc is not None and ev_dt < prune_cutoff_utc:
                        continue

                    matched_dt: Optional[datetime] = None
                    if entry.turn_starts:
                        for _, _, c_iso, s_prov, t_orig, t_human in reversed(entry.turn_starts):
                            t_dt = _parse_iso_dt(c_iso)
                            if t_dt is None:
                                continue
                            t_local = t_dt.astimezone(target_tz).date()
                            if end_d is not None and t_local > end_d:
                                continue
                            if start_d is not None and t_local < start_d:
                                break
                            t_prov = str(
                                s_prov
                                or (tab_rec.get("agent_type") if tab_rec else "")
                                or entry.last_agent_type
                                or "unknown"
                            ).lower()
                            if prov_norm and t_prov != prov_norm:
                                continue
                            if not include_automated and not t_human:
                                continue
                            if orig_norm and t_orig.lower() != orig_norm:
                                continue
                            matched_dt = t_dt
                            break
                    else:
                        ev_local = ev_dt.astimezone(target_tz).date()
                        ev_prov = str(entry.last_agent_type or "unknown").lower()
                        if (
                            (start_d is None or ev_local >= start_d)
                            and (end_d is None or ev_local <= end_d)
                            and (not prov_norm or ev_prov == prov_norm)
                        ):
                            matched_dt = ev_dt

                    if matched_dt is not None:
                        candidates.append((matched_dt, entry, cand_tab))

                candidates.sort(key=lambda c: (c[0], c[1].stream_id), reverse=True)
                total_matched_streams = len(candidates)

                cached_parsed_fps: Dict[Tuple[int, int, str], str] = {}
                if rollup_db is not None and candidates:
                    try:
                        for p_sid, p_idle, p_sh, p_fp in rollup_db.execute(
                            "SELECT stream_id, idle_threshold, steer_hash, fingerprint "
                            "FROM stream_parsed_cache WHERE idle_threshold = ?",
                            (idle_threshold_seconds,),
                        ).fetchall():
                            cached_parsed_fps[(int(p_sid), int(p_idle), str(p_sh))] = str(p_fp)
                    except sqlite3.Error:
                        cached_parsed_fps = {}

                pending_parsed_writes: List[Tuple[int, int, str, str, bytes]] = []
                for _, entry, cand_tab in candidates[: max(1, max_sessions)]:
                    steer_ids: Set[str] = set()
                    if cand_tab:
                        for g in meta.goals_by_tab.get(cand_tab, []):
                            for rtid in g.get("review_steer_turn_ids") or []:
                                if isinstance(rtid, str):
                                    steer_ids.add(rtid)
                    parsed = _load_parsed_stream_from_sqlite(
                        db,
                        db_key,
                        entry.stream_id,
                        entry.stream_name,
                        entry.generation,
                        entry.dictionary,
                        idle_threshold_seconds=idle_threshold_seconds,
                        goal_review_steer_ids=steer_ids or None,
                        known_max_seq=entry.max_seq,
                        fingerprint=entry.fingerprint,
                        rollup_db=rollup_db,
                        cached_parsed_fps=cached_parsed_fps,
                        pending_parsed_writes=pending_parsed_writes,
                    )
                    parsed_streams.append(parsed)

                if rollup_db is not None and pending_parsed_writes:
                    try:
                        with rollup_db:
                            rollup_db.executemany(
                                """INSERT OR REPLACE INTO stream_parsed_cache
                                   (stream_id, idle_threshold, steer_hash, fingerprint, parsed_zblob)
                                   VALUES (?, ?, ?, ?, ?)""",
                                pending_parsed_writes,
                            )
                    except sqlite3.Error:
                        pass
        elif db_path is None:
            # Legacy JSONL fallback when no SQLite exists
            s_root = _resolve_active_state_root()
            for ws_dir in s_root.iterdir() if s_root.is_dir() else []:
                s_dir = ws_dir / "agent_streams"
                if not s_dir.is_dir():
                    continue
                for jf in sorted(s_dir.glob("*.jsonl")):
                    p = _load_parsed_stream_from_jsonl(
                        jf, idle_threshold_seconds=idle_threshold_seconds
                    )
                    if p is not None:
                        parsed_streams.append(p)
            total_matched_streams = len(parsed_streams)

        # Filter turns by date window, origin, workspace, archived
        all_turns: List[_st.TurnTimingRecord] = []
        all_step_waits: List[int] = []
        all_tool_samples: List[_ToolSample] = []
        session_items: List[_st.SessionTimingIndexItem] = []
        kept_parsed: List[_ParsedStream] = []

        for p in parsed_streams:
            title, surface, ws_id, ws_name, archived = _resolve_session_metadata(
                p.session_id, p.tab_id, p.provider, meta
            )
            if not include_archived and archived:
                continue
            if workspace_id and ws_id != workspace_id:
                continue
            if provider and p.provider.lower() != provider.strip().lower():
                continue

            matched_turns: List[_st.TurnTimingRecord] = []
            for t in p.turns:
                if not include_automated and not t.is_human_origin:
                    continue
                if origin and t.origin.lower() != origin.strip().lower():
                    continue
                t_dt = _parse_iso_dt(t.started_at)
                if t_dt is None:
                    continue
                t_local_date = t_dt.astimezone(target_tz).date()
                if start_d is not None and t_local_date < start_d:
                    continue
                if end_d is not None and t_local_date > end_d:
                    continue
                matched_turns.append(t)

            if not matched_turns:
                continue

            kept_parsed.append(p)
            all_turns.extend(matched_turns)
            for t in matched_turns:
                all_step_waits.extend(p.step_waits_by_turn.get(t.turn_id, ()))
                all_tool_samples.extend(p.tool_samples_by_turn.get(t.turn_id, ()))

            sph = _sum_phases([t.phases for t in matched_turns])
            act = sph.agent_active_ms
            llm_s = round(sph.llm_total_ms / act, 4) if act > 0 else 0.0
            tool_s = round(sph.tool_total_ms / act, 4) if act > 0 else 0.0
            rew_s = round(sph.rework_agent_ms / act, 4) if act > 0 else 0.0
            s_ttft = compute_latency_stats(
                [t.ttft_ms for t in matched_turns if t.ttft_ms is not None]
            )
            s_models = sorted({t.model for t in matched_turns if t.model})
            s_bns, _ = diagnose_bottlenecks_and_recommendations(
                phases=sph,
                turns=matched_turns,
                top_tools=[],
                cache_correlation=compute_cache_correlation(matched_turns),
                total_llm_steps=sum(t.llm_steps for t in matched_turns),
                total_tool_calls=sum(t.tool_calls for t in matched_turns),
                total_tool_failed_calls=sum(t.tool_failed_calls for t in matched_turns),
                total_condense_count=sum(t.condense_count for t in matched_turns),
                total_reconnect_attempts=sum(t.reconnect_attempts for t in matched_turns),
                total_error_count=sum(t.error_count for t in matched_turns),
            )
            session_items.append(
                _st.SessionTimingIndexItem(
                    session_id=p.session_id,
                    tab_id=p.tab_id,
                    title=title,
                    provider=p.provider,
                    models=s_models,
                    surface=surface,
                    workspace_id=ws_id,
                    workspace_name=ws_name,
                    archived=archived,
                    turns=len(matched_turns),
                    failed_or_cancelled_turns=sum(
                        1 for t in matched_turns if t.status in ("failed", "cancelled")
                    ),
                    agent_active_ms=act,
                    llm_share=llm_s,
                    tool_share=tool_s,
                    rework_share=rew_s,
                    p50_ttft_ms=s_ttft.p50_ms,
                    error_count=sum(t.error_count for t in matched_turns),
                    top_bottleneck=s_bns[0].code if s_bns else None,
                    last_activity_at=matched_turns[-1].ended_at,
                )
            )

    session_items.sort(key=lambda s: -s.agent_active_ms)
    phases = _sum_phases([t.phases for t in all_turns])
    shares = compute_phase_shares(phases)

    # Provider summaries
    by_prov_turns: Dict[str, List[_st.TurnTimingRecord]] = {}
    by_prov_sessions: Dict[str, Set[str]] = {}
    for t in all_turns:
        by_prov_turns.setdefault(t.provider, []).append(t)
        by_prov_sessions.setdefault(t.provider, set()).add(t.session_id)
    by_provider: List[_st.ProviderTimingSummary] = []
    for prov, items in by_prov_turns.items():
        pph = _sum_phases([x.phases for x in items])
        inp_sum = sum(x.input_tokens for x in items)
        cached_sum = sum(x.cached_tokens for x in items)
        by_provider.append(
            _st.ProviderTimingSummary(
                provider=prov,
                sessions=len(by_prov_sessions.get(prov, set())),
                turns=len(items),
                completed_turns=sum(1 for x in items if x.status == "completed"),
                failed_turns=sum(1 for x in items if x.status == "failed"),
                cancelled_turns=sum(1 for x in items if x.status == "cancelled"),
                phases=pph,
                ttft=compute_latency_stats([x.ttft_ms for x in items if x.ttft_ms is not None]),
                turn_duration=compute_latency_stats([x.phases.agent_active_ms for x in items]),
                llm_steps=sum(x.llm_steps for x in items),
                tool_calls=sum(x.tool_calls for x in items),
                tool_failed_calls=sum(x.tool_failed_calls for x in items),
                error_count=sum(x.error_count for x in items),
                reconnect_attempts=sum(x.reconnect_attempts for x in items),
                condense_count=sum(x.condense_count for x in items),
                rework_rate=(
                    round(pph.rework_agent_ms / pph.agent_active_ms, 4)
                    if pph.agent_active_ms > 0
                    else 0.0
                ),
                cache_hit_rate=round(cached_sum / inp_sum, 4) if inp_sum > 0 else None,
            )
        )
    by_provider.sort(key=lambda p: -p.phases.agent_active_ms)

    # Model summaries
    by_mod_turns: Dict[Tuple[str, str], List[_st.TurnTimingRecord]] = {}
    for t in all_turns:
        if t.model:
            by_mod_turns.setdefault((t.provider, t.model), []).append(t)
    by_model: List[_st.ModelTimingSummary] = []
    for (prov, mod), items in by_mod_turns.items():
        mph = _sum_phases([x.phases for x in items])
        steps_sum = sum(x.llm_steps for x in items)
        inp_sum = sum(x.input_tokens for x in items)
        cached_sum = sum(x.cached_tokens for x in items)
        out_sum = sum(x.output_tokens for x in items)
        stream_ms = mph.llm_thinking_ms + mph.llm_output_ms
        by_model.append(
            _st.ModelTimingSummary(
                provider=prov,
                model=mod,
                turns=len(items),
                phases=mph,
                ttft=compute_latency_stats([x.ttft_ms for x in items if x.ttft_ms is not None]),
                turn_duration=compute_latency_stats([x.phases.agent_active_ms for x in items]),
                avg_step_wait_ms=int(round(mph.llm_wait_ms / steps_sum)) if steps_sum > 0 else 0,
                cache_hit_rate=round(cached_sum / inp_sum, 4) if inp_sum > 0 else None,
                effective_output_tps=(
                    round(out_sum / (stream_ms / 1000.0), 1)
                    if out_sum > 0 and stream_ms >= 200
                    else None
                ),
            )
        )
    by_model.sort(key=lambda m: -m.phases.agent_active_ms)

    # Daily series
    by_day: Dict[str, List[_st.TurnTimingRecord]] = {}
    for t in all_turns:
        dt = _parse_iso_dt(t.started_at)
        if dt is None:
            continue
        day_str = dt.astimezone(target_tz).date().isoformat()
        by_day.setdefault(day_str, []).append(t)
    daily_series: List[_st.DailyTimingPoint] = []
    for day_str in sorted(by_day.keys()):
        items = by_day[day_str]
        dph = _sum_phases([x.phases for x in items])
        daily_series.append(
            _st.DailyTimingPoint(
                date=day_str,
                label=day_str[5:],
                sessions=len({x.session_id for x in items}),
                turns=len(items),
                agent_active_ms=dph.agent_active_ms,
                llm_total_ms=dph.llm_total_ms,
                tool_total_ms=dph.tool_total_ms,
                subagent_wait_ms=dph.subagent_wait_ms,
                context_condense_ms=dph.context_condense_ms,
                retry_reconnect_ms=dph.retry_reconnect_ms,
                rework_agent_ms=dph.rework_agent_ms,
                human_approval_wait_ms=dph.human_approval_wait_ms,
                error_count=sum(x.error_count for x in items),
            )
        )

    total_llm_steps = sum(t.llm_steps for t in all_turns)
    total_tool_calls = sum(t.tool_calls for t in all_turns)
    total_tool_failed = sum(t.tool_failed_calls for t in all_turns)
    total_condense = sum(t.condense_count for t in all_turns)
    total_reconnects = sum(t.reconnect_attempts for t in all_turns)
    total_errors = sum(t.error_count for t in all_turns)
    total_approvals = sum(t.approval_count for t in all_turns)
    tool_par = (
        round(phases.tool_cumulative_ms / phases.tool_total_ms, 2)
        if phases.tool_total_ms > 0 and phases.tool_cumulative_ms > 0
        else 1.0
    )
    avg_tools_step = round(total_tool_calls / total_llm_steps, 2) if total_llm_steps > 0 else 0.0
    rework_rate = (
        round(phases.rework_agent_ms / phases.agent_active_ms, 4)
        if phases.agent_active_ms > 0
        else 0.0
    )

    cache_corr = compute_cache_correlation(all_turns)
    top_tools = _aggregate_tools(
        all_tool_samples,
        total_tool_ms=phases.tool_total_ms,
        total_agent_ms=phases.agent_active_ms,
    )
    bottlenecks, recommendations = diagnose_bottlenecks_and_recommendations(
        phases=phases,
        turns=all_turns,
        top_tools=top_tools,
        cache_correlation=cache_corr,
        total_llm_steps=total_llm_steps,
        total_tool_calls=total_tool_calls,
        total_tool_failed_calls=total_tool_failed,
        total_condense_count=total_condense,
        total_reconnect_attempts=total_reconnects,
        total_error_count=total_errors,
    )

    report = _st.TimingOverviewReport(
        generated_at=now_iso,
        time_range=norm_range,
        timezone=tz_label,
        start_date=start_d.isoformat() if start_d else None,
        end_date=end_d.isoformat() if end_d else None,
        idle_threshold_seconds=idle_threshold_seconds,
        include_automated=include_automated,
        filters={
            k: v
            for k, v in {
                "workspace_id": workspace_id,
                "provider": provider,
                "origin": origin,
                "include_archived": include_archived,
                "max_sessions": max_sessions,
            }.items()
            if v is not None
        },
        sessions_analyzed=len(kept_parsed),
        sessions_total_matched=total_matched_streams,
        turns_total=len(all_turns),
        completed_turns=sum(1 for t in all_turns if t.status == "completed"),
        failed_turns=sum(1 for t in all_turns if t.status == "failed"),
        cancelled_turns=sum(1 for t in all_turns if t.status == "cancelled"),
        rework_turns=sum(1 for t in all_turns if t.is_rework),
        rework_rate=rework_rate,
        phases=phases,
        phase_shares=shares,
        ttft=compute_latency_stats([t.ttft_ms for t in all_turns if t.ttft_ms is not None]),
        turn_duration=compute_latency_stats([t.phases.agent_active_ms for t in all_turns]),
        llm_step_wait=compute_latency_stats(all_step_waits),
        tool_call_latency=compute_latency_stats(
            [s.duration_ms for s in all_tool_samples if s.category != "approval"]
        ),
        total_llm_steps=total_llm_steps,
        total_tool_calls=total_tool_calls,
        total_tool_failed_calls=total_tool_failed,
        tool_parallelism=tool_par,
        avg_tools_per_llm_step=avg_tools_step,
        total_condense_count=total_condense,
        total_reconnect_attempts=total_reconnects,
        total_error_count=total_errors,
        total_approval_count=total_approvals,
        cache_correlation=cache_corr,
        by_provider=by_provider,
        by_model=by_model,
        by_origin=_aggregate_origins(all_turns),
        top_tools=top_tools,
        top_sessions=session_items[:50],
        daily_series=daily_series,
        bottlenecks=bottlenecks,
        recommendations=recommendations,
        data_quality=_build_data_quality(kept_parsed, [p.provider for p in by_provider]),
    )
    report._matched_turns = all_turns
    return report


def _ms_between(start_raw: Any, end_raw: Any) -> Optional[int]:
    s_dt = _parse_iso_dt(start_raw)
    e_dt = _parse_iso_dt(end_raw)
    if s_dt is None or e_dt is None:
        return None
    diff = int(round((e_dt - s_dt).total_seconds() * 1000))
    return diff if diff >= 0 else None


def analyze_task_timing_sync(
    task_id: str,
    *,
    idle_threshold_seconds: int = _DEFAULT_IDLE_THRESHOLD_S,
    db_path: Optional[Path] = None,
) -> _st.TaskTimingReport:
    """Compute timing & bottleneck rollup for a Workspace Task (worker + reviewer + lifecycle)."""
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with _open_db(db_path) as (db, db_key):
        meta = _load_hub_meta(db, explicit_db_path=db_path is not None)
        task = meta.tasks_by_id.get(task_id)
        if task is None:
            # Support prefix lookup
            matches = [v for k, v in meta.tasks_by_id.items() if k.startswith(task_id)]
            if len(matches) == 1:
                task = matches[0]
        if task is None:
            raise KeyError(f"Workspace task not found: {task_id}")

        ws_id = str(task.get("workspace_id") or "")
        ws_name = meta.workspace_names.get(ws_id, ws_id or "unknown")
        exec_ref = _as_dict(task.get("execution_ref"))
        worker_sid = task.get("session_id") or exec_ref.get("session_id")
        raw_reviewer_sid = task.get("review_session_id")
        reviewer_sid = raw_reviewer_sid
        if isinstance(raw_reviewer_sid, str) and raw_reviewer_sid.startswith("subagent-reviewer:"):
            sa_id = raw_reviewer_sid.split(":", 1)[1].strip()
            sa_rec = meta.subagents_by_id.get(sa_id)
            if isinstance(sa_rec, dict) and isinstance(sa_rec.get("tab_id"), str):
                reviewer_sid = f"terminal-tab-{sa_rec['tab_id']}"

        t_start = _parse_iso_dt(task.get("started_at") or task.get("created_at"))
        t_end = _parse_iso_dt(
            task.get("completed_at")
            or task.get("human_acceptance_requested_at")
            or task.get("failed_at")
            or task.get("manual_aborted_at")
            or task.get("updated_at")
        )

        def _load_windowed(sid_val: Any) -> Tuple[List[_st.TurnTimingRecord], List[_ToolSample]]:
            if not isinstance(sid_val, str) or not sid_val or db is None:
                return [], []
            row = _find_stream_row(db, sid_val)
            if row is None:
                return [], []
            sid_int, sname, gen, zdict = row
            parsed = _load_parsed_stream_from_sqlite(
                db,
                db_key,
                sid_int,
                sname,
                gen,
                zdict,
                idle_threshold_seconds=idle_threshold_seconds,
            )
            matched: List[_st.TurnTimingRecord] = []
            for tr in parsed.turns:
                dt = _parse_iso_dt(tr.started_at)
                if dt is None:
                    continue
                if t_start and dt < t_start - timedelta(seconds=5):
                    continue
                if t_end and dt > t_end + timedelta(seconds=60):
                    continue
                matched.append(tr)
            samples = [s for tr in matched for s in parsed.tool_samples_by_turn.get(tr.turn_id, ())]
            return matched, samples

        worker_turns, worker_samples = _load_windowed(worker_sid)
        reviewer_turns, reviewer_samples = _load_windowed(reviewer_sid)

        worker_phases = _sum_phases([t.phases for t in worker_turns])
        reviewer_phases = _sum_phases([t.phases for t in reviewer_turns])
        combined_phases = _sum_phases([worker_phases, reviewer_phases])
        all_turns = [*worker_turns, *reviewer_turns]
        all_samples = [*worker_samples, *reviewer_samples]

        queue_wait_ms = _ms_between(
            task.get("queued_at") or task.get("created_at"), task.get("started_at")
        )
        review_wait_ms = _ms_between(
            task.get("review_requested_at"),
            task.get("review_completed_at") or task.get("reviewed_at"),
        )
        acceptance_wait_ms = _ms_between(
            task.get("human_acceptance_requested_at"),
            task.get("human_accepted_at"),
        )
        wall_lifecycle_ms = _ms_between(
            task.get("created_at"),
            task.get("completed_at") or task.get("failed_at") or task.get("updated_at"),
        )

        top_tools = _aggregate_tools(
            all_samples,
            total_tool_ms=combined_phases.tool_total_ms,
            total_agent_ms=combined_phases.agent_active_ms,
        )
        bottlenecks, recommendations = diagnose_bottlenecks_and_recommendations(
            phases=combined_phases,
            turns=all_turns,
            top_tools=top_tools,
            cache_correlation=compute_cache_correlation(all_turns),
            total_llm_steps=sum(t.llm_steps for t in all_turns),
            total_tool_calls=sum(t.tool_calls for t in all_turns),
            total_tool_failed_calls=sum(t.tool_failed_calls for t in all_turns),
            total_condense_count=sum(t.condense_count for t in all_turns),
            total_reconnect_attempts=sum(t.reconnect_attempts for t in all_turns),
            total_error_count=sum(t.error_count for t in all_turns),
            human_acceptance_wait_ms=acceptance_wait_ms,
            review_cycle=int(task.get("review_cycle") or 0),
        )

        note = ""
        if not worker_turns and not reviewer_turns:
            note = "No matching stream turns found within the task execution window (initiator or archived session)."

        return _st.TaskTimingReport(
            generated_at=now_iso,
            task_id=str(task.get("id") or task_id),
            workspace_id=ws_id,
            workspace_name=ws_name,
            title=str(task.get("title") or task_id),
            status=str(task.get("status") or "unknown"),
            task_mode=str(task.get("task_mode") or "direct"),
            execution_control=str(task.get("execution_control") or "workspace"),
            session_id=str(worker_sid) if worker_sid else None,
            review_session_id=str(reviewer_sid) if reviewer_sid else None,
            review_cycle=int(task.get("review_cycle") or 0),
            review_attempts=int(task.get("review_attempts") or 0),
            created_at=str(task.get("created_at")) if task.get("created_at") else None,
            started_at=str(task.get("started_at")) if task.get("started_at") else None,
            completed_at=str(task.get("completed_at")) if task.get("completed_at") else None,
            wall_lifecycle_ms=wall_lifecycle_ms,
            queue_wait_ms=queue_wait_ms,
            review_wait_ms=review_wait_ms,
            human_acceptance_wait_ms=acceptance_wait_ms,
            worker_turns=len(worker_turns),
            reviewer_turns=len(reviewer_turns),
            worker_phases=worker_phases,
            reviewer_phases=reviewer_phases,
            combined_phases=combined_phases,
            top_tools=top_tools,
            bottlenecks=bottlenecks,
            recommendations=recommendations,
            coverage_note=note,
        )


async def read_session_timing(
    session_or_tab_id: str,
    *,
    idle_threshold_seconds: int = _DEFAULT_IDLE_THRESHOLD_S,
    include_children: bool = True,
) -> _st.SessionTimingReport:
    return await asyncio.to_thread(
        analyze_session_timing_sync,
        session_or_tab_id,
        idle_threshold_seconds=idle_threshold_seconds,
        include_children=include_children,
    )


async def read_timing_overview(
    *,
    time_range: Optional[str] = "7d",
    workspace_id: Optional[str] = None,
    provider: Optional[str] = None,
    origin: Optional[str] = None,
    include_archived: bool = True,
    include_automated: bool = False,
    idle_threshold_seconds: int = _DEFAULT_IDLE_THRESHOLD_S,
    max_sessions: int = 200,
    tz: Optional[str] = None,
    utc_offset_minutes: Optional[int] = None,
    as_of_date: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> _st.TimingOverviewReport:
    return await asyncio.to_thread(
        analyze_timing_overview_sync,
        time_range=time_range,
        workspace_id=workspace_id,
        provider=provider,
        origin=origin,
        include_archived=include_archived,
        include_automated=include_automated,
        idle_threshold_seconds=idle_threshold_seconds,
        max_sessions=max_sessions,
        tz=tz,
        utc_offset_minutes=utc_offset_minutes,
        as_of_date=as_of_date,
        start_date=start_date,
        end_date=end_date,
    )


async def read_task_timing(
    task_id: str,
    *,
    idle_threshold_seconds: int = _DEFAULT_IDLE_THRESHOLD_S,
) -> _st.TaskTimingReport:
    return await asyncio.to_thread(
        analyze_task_timing_sync,
        task_id,
        idle_threshold_seconds=idle_threshold_seconds,
    )
