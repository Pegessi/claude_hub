"""Payload-level forensic root-cause mining and before/after window verification.

Strictly read-only over `~/.claude_hub/storage.sqlite3` (or the active Hub SQLite store).
Transforms macro timing distribution into specific, evidence-backed optimization playbooks
and provides objective window-vs-window comparison (`timing compare`) with sample-size
guardrails.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..models.schema_domains import session_timing as _st
from .session_timing import _window_bounds, analyze_timing_overview_sync
from .session_timing_diagnosis import format_duration_ms
from .session_timing_parser import (
    _load_hub_meta,
    _open_db,
    _parse_iso_dt,
    _resolve_session_metadata,
    resolve_turn_origin_from_event,
)
from .session_timing_rollup import (
    load_forensic_turns_cached,
    load_stream_index_fast,
    open_rollup_db,
)
from .token_usage_helpers import (
    _session_id_from_stream_name,
    normalize_time_range,
    resolve_usage_timezone,
)

_SHELL_TOOLS = frozenset({"shell", "bash", "exec", "exec_command", "run_command", "wait"})
_SEARCH_TOOLS = frozenset({"glob", "grep", "find", "search", "ripgrep", "filesearch"})
_SUBAGENT_TOOLS = frozenset({"task", "fork", "spawnagent", "queryagent", "sendinput", "agent"})


def _extract_cmd(tool_name: str, args: Any) -> str:
    if isinstance(args, str):
        return args.strip().replace("\n", " ")[:220]
    if not isinstance(args, dict):
        return ""
    for key in (
        "command",
        "cmd",
        "code",
        "script",
        "path",
        "file_path",
        "target_file",
        "glob_pattern",
        "pattern",
        "query",
        "url",
        "prompt",
    ):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().replace("\n", " ")[:220]
    if "yield_time_ms" in args or "cell_id" in args:
        return (
            f"wait(cell_id={args.get('cell_id', '-')}, "
            f"yield_time_ms={args.get('yield_time_ms', '-')})"
        )
    try:
        return json.dumps(args, ensure_ascii=False)[:200]
    except Exception:
        return str(args)[:200]


def _classify_slow_cmd(tool_name: str, cmd: str) -> str:
    tn = tool_name.lower()
    c = cmd.lower()
    if (
        tn == "wait"
        or "yield_time_ms" in c
        or "sleep " in c
        or "while " in c
        or "--wait" in c
        or "tail -f" in c
        or "watch " in c
    ):
        return "polling / sleep / wait"
    if any(
        tok in c
        for tok in (
            "pytest",
            "verify.sh",
            "vitest",
            "npm test",
            "pnpm test",
            "cargo test",
        )
    ):
        return "test / verify.sh"
    if any(tok in c for tok in ("ssh ", "scp ", "rsync ")):
        return "remote ssh / scp"
    if any(
        tok in c for tok in ("ollama-cli", "aws ", "curl ", "http://", "https://", "claude-hub ")
    ):
        return "cli / api / network"
    if any(tok in c for tok in ("uv ", "pip ", "pnpm ", "npm ", "cargo build", "make ", "cmake")):
        return "build / pkg install"
    if "git " in c:
        return "git ops"
    if "python" in c or "tools.run_command" in c:
        return "python / exec script"
    if any(tok in c for tok in ("rg ", "grep ", "find ", "ls ", "cat ", "head ", "sed ", "awk ")):
        return "shell inspect"
    return "other shell"


def _classify_failure(provider: str, tool_name: str, cmd: str, err_text: str) -> Tuple[str, str]:
    tn = tool_name.lower()
    t = (err_text or "").lower()
    c = (cmd or "").lower()

    if tn in _SEARCH_TOOLS and ("timed out" in t or "timeout" in t):
        return ("search_timeout", "Glob / Grep 25s 搜索超时（大目录未忽略）")
    if (
        provider == "maso"
        and tn == "exec"
        and (
            "syntaxerror" in t
            or "unescaped backtick" in t
            or "unexpected token" in t
            or "unexpected identifier" in t
        )
    ):
        return ("maso_js_syntax", "MASO exec JS 语法/反引号转义报错")
    if tn in _SUBAGENT_TOOLS and (
        "keepalive" in t or "resource_exhausted" in t or "timed out" in t or "timeout" in t
    ):
        return ("subagent_transport_fail", "长时 Subagent Task 断连 / 超时 / 配额耗尽")
    if "modulenotfounderror" in t or "importerror" in t or "traceback (most recent call last)" in t:
        return ("python_traceback", "Python 脚本运行异常 / 缺 venv 依赖")
    if (
        "not a git repository" in t
        or "no such file" in t
        or "does not exist" in t
        or "command not found" in t
    ):
        return ("path_or_cwd_missing", "路径不存在 / 错误工作目录 / 缺命令")
    if (
        "pytest" in c
        or "verify.sh" in c
        or "assertionerror" in t
        or "failed (" in t
        or "==== failures ====" in t
    ):
        return ("test_verification_fail", "测试 / verify.sh 执行失败")
    if "401" in t or "403" in t or "permission denied" in t or "unauthorized" in t:
        return ("auth_permission", "权限 / 鉴权失败 (401/403/Permission)")
    if "timed out" in t or "timeout" in t:
        return ("cmd_timeout", "命令执行超时")
    if "429" in t or "rate limit" in t or "capacity" in t or "503" in t or "overloaded" in t:
        return ("rate_limit", "限流 / 配额 / 过载 (429/503)")
    if "old_string" in t or "not unique" in t or "did not match" in t or "failed to apply" in t:
        return ("edit_mismatch", "文件编辑上下文不匹配")
    if any(tok in t for tok in ("connection", "refused", "network", "eof")):
        return ("network_error", "网络连接 / 端口拒绝")
    if not t.strip():
        return ("silent_nonzero_exit", "无错误文本的非零退出（多为探测/grep/空结果）")
    return ("other_tool_error", "其他命令非零退出")


def _extract_error_tail(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    for ln in reversed(lines[-12:]):
        low = ln.lower()
        if any(
            k in low
            for k in (
                "error",
                "exception",
                "fatal:",
                "timed out",
                "not found",
                "no such file",
                "denied",
                "syntaxerror",
                "failed",
            )
        ):
            return ln[:220]
    return " | ".join(lines[-2:])[:220]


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

                for seq, kind, dt, meta in parsed:
                    if meta.get("sub"):
                        continue

                    if kind == "tool_call_started":
                        cid = str(meta.get("cid") or f"seq-{seq}")
                        tname = str(meta.get("tname") or "unknown")
                        cmd = str(meta.get("cmd") or "")
                        open_tools[cid] = (dt, tname, cmd)
                        if not cur_step_tools:
                            cur_step_start = dt
                        cur_step_tools.append(tname)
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

                        if dur_ms >= 20000 and tname.lower() in _SHELL_TOOLS:
                            cat = _classify_slow_cmd(tname, cmd)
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
                            cl_id, cl_lbl = _classify_failure(turn_prov, tname, cmd, err_tail)
                            cl = fail_clusters[cl_id]
                            cl["label"] = cl_lbl
                            cl["count"] += 1
                            cl["total_ms"] += dur_ms
                            cl["providers"][turn_prov] += 1
                            cl["tools"][tname] += 1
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
                        elif "runtime was no longer available" in low or "went silent" in low:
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

                    elif kind == "turn_completed":
                        turn_status = str(meta.get("status") or "completed").lower()

                # Serial single-tool chains (exclude MASO Code Mode exec batch container)
                if len(tool_steps) >= 6:

                    def _is_atomic_single(tl: List[str]) -> bool:
                        return len(tl) == 1 and not (turn_prov == "maso" and tl[0] == "exec")

                    single_count = sum(1 for _, _, tl in tool_steps if _is_atomic_single(tl))
                    inter_wait_ms = 0
                    serial_tools: Counter[str] = Counter()
                    for i in range(1, len(tool_steps)):
                        if _is_atomic_single(tool_steps[i - 1][2]) and _is_atomic_single(
                            tool_steps[i][2]
                        ):
                            gap = int(
                                (tool_steps[i][0] - tool_steps[i - 1][1]).total_seconds() * 1000
                            )
                            if 0 < gap <= 300000:
                                inter_wait_ms += gap
                            serial_tools[tool_steps[i][2][0]] += 1
                    if single_count >= 6 and inter_wait_ms >= 120000:
                        sp = serial_by_provider[turn_prov]
                        sp["turns"] += 1
                        sp["single_steps"] += single_count
                        sp["total_steps"] += len(tool_steps)
                        sp["inter_step_wait_ms"] += inter_wait_ms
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

    slow_calls.sort(key=lambda x: -x.duration_ms)
    serial_turns.sort(key=lambda x: -x.inter_step_wait_ms)
    cancel_turns.sort(key=lambda x: -x.sunk_ms)
    long_tasks.sort(key=lambda x: -int(x["duration_ms"]))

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
    total_serial_steps = sum(x.single_steps for x in serial_turns)
    total_serial_wait_ms = sum(x.inter_step_wait_ms for x in serial_turns)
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

    kpis = _st.ForensicKpiSnapshot(
        serial_single_steps=total_serial_steps,
        serial_inter_step_wait_ms=total_serial_wait_ms,
        sync_polling_calls=poll_calls,
        sync_polling_ms=poll_ms,
        subagent_task_sunk_ms=task_sunk_ms,
        provider_delivery_failures=rel_cnt,
        env_path_errors=env_err_cnt,
        search_timeouts=search_timeout_cnt,
        maso_js_syntax_errors=maso_js_cnt,
    )

    playbooks: List[_st.ActionablePlaybookItem] = []

    if total_serial_wait_ms >= 300000:
        prov_summary = ", ".join(
            f"{p}: {v['single_steps']}单步 ({v['inter_step_wait_ms'] / 3600000:.1f}h)"
            for p, v in sorted(
                serial_by_provider.items(), key=lambda kv: -kv[1]["inter_step_wait_ms"]
            )
        )
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="batch-serial-tool-steps",
                priority="high" if total_serial_wait_ms >= 3600000 else "medium",
                category="Prompt 与 Skill 约束",
                title="合并串行单工具调用，压减 LLM 往返等待次数",
                impact_ms=total_serial_wait_ms,
                estimated_save_ms=int(total_serial_wait_ms * 0.35),
                occurrence_count=total_serial_steps,
                why=(
                    f"窗口内共有 {len(serial_turns)} 轮出现连续单工具串行（累计 {total_serial_steps} 步），"
                    f"步间等待消耗 {format_duration_ms(total_serial_wait_ms)}（{prov_summary}）。"
                ),
                concrete_fix=(
                    "1) 在高频仓库 AGENTS.md / Cursor Rules / Skill 中约束：探索期并行发起独立 Read/Grep，"
                    "多个只读检查或构建+测试合并为单条脚本一次执行。\n"
                    "2) MASO Code Mode 下在单次 exec 中用 Promise.all 并行读文件并顺序执行验证。"
                ),
                verification=(
                    f"当前基线：{len(serial_turns)} 轮串行链 / {total_serial_steps} 单步；"
                    "目标：Tools/LLM Step >= 1.8，步间等待下降 >= 30%。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=x.tab_id,
                        session_title=x.session_title,
                        provider=x.provider,
                        turn_id=x.turn_id,
                        metric=(
                            f"{x.single_steps}/{x.total_steps} 单步 · "
                            f"步间等 {format_duration_ms(x.inter_step_wait_ms)}"
                        ),
                        snippet="高频串行工具: "
                        + ", ".join(f"{t.tool}×{t.count}" for t in x.top_tools),
                    )
                    for x in serial_turns[:6]
                ],
            )
        )

    if poll_ms >= 300000:
        poll_samples = [x for x in slow_calls if x.category == "polling / sleep / wait"][:6]
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="replace-sync-polling-with-async",
                priority="high" if poll_ms >= 1800000 else "medium",
                category="编排模式改造",
                title="用后台异步/定时唤醒替代同步 sleep / while / wait 阻塞轮询",
                impact_ms=poll_ms,
                estimated_save_ms=int(poll_ms * 0.70),
                occurrence_count=poll_calls,
                why=(
                    f"共 {poll_calls} 次同步命令耗在 sleep/while 轮询或长 wait 上，"
                    f"累计阻塞 {format_duration_ms(poll_ms)}。"
                ),
                concrete_fix=(
                    "1) 远程任务/评测/镜像轮询：改用 "
                    '`claude-hub schedule create --kind chat_turn --tab-id "$CLAUDE_HUB_TAB_ID" --delay 5m`。\n'
                    "2) 等待子 Agent：改用 `claude-hub agent run --background`，完成后由 Hub 自动回调唤醒。"
                ),
                verification=(
                    f"当前基线：{poll_calls} 次同步轮询 / {format_duration_ms(poll_ms)}；"
                    "目标：同步轮询耗时下降 >= 70%。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=x.tab_id,
                        session_title=x.session_title,
                        provider=x.provider,
                        turn_id=x.turn_id,
                        metric=f"{format_duration_ms(x.duration_ms)} ({x.tool})",
                        snippet=x.cmd,
                    )
                    for x in poll_samples
                ],
            )
        )

    if task_sunk_ms >= 600000 or len(long_tasks) >= 3:
        task_ev: List[_st.ForensicEvidenceItem] = []
        for c in [x for x in cancel_turns if "Subagent Task" in x.bucket][:4]:
            task_ev.append(
                _st.ForensicEvidenceItem(
                    tab_id=c.tab_id,
                    session_title=c.session_title,
                    provider=c.provider,
                    turn_id=c.turn_id,
                    metric=f"{format_duration_ms(c.sunk_ms)} ({c.status})",
                    snippet=c.detail,
                )
            )
        for lt in long_tasks[:3]:
            if len(task_ev) < 6:
                task_ev.append(
                    _st.ForensicEvidenceItem(
                        tab_id=str(lt["tab_id"]),
                        session_title=str(lt["session_title"]),
                        provider=str(lt["provider"]),
                        turn_id=str(lt["turn_id"]),
                        metric=(
                            f"{format_duration_ms(int(lt['duration_ms']))} "
                            f"{'FAIL' if lt['failed'] else 'OK'}"
                        ),
                        snippet=str(lt["error"] or lt["cmd"])[:160],
                    )
                )
        eff_task_ms = task_sunk_ms or sum(int(x["duration_ms"]) for x in long_tasks)
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="split-monolithic-subagent-tasks",
                priority="high" if task_sunk_ms >= 3600000 else "medium",
                category="编排模式改造",
                title="拆分超长单体 Cursor Task，改用可落盘的 Hub 后台子任务",
                impact_ms=eff_task_ms,
                estimated_save_ms=int(eff_task_ms * 0.65),
                occurrence_count=len(long_tasks)
                + sum(1 for c in cancel_turns if "Subagent Task" in c.bucket),
                why=(
                    f"超长同步 Subagent Task 沉没 {format_duration_ms(eff_task_ms)}，"
                    "易因 HTTP/2 keepalive 超时或 resource_exhausted 导致整段工作归零。"
                ),
                concrete_fix=(
                    "1) 预计 >15m 的子任务改用 `claude-hub agent run --background` 或 `task run`。\n"
                    "2) 要求阶段产物/结论先落盘到工作目录，支持断点续跑。"
                ),
                verification=(
                    f"当前基线：Task 中断/失败沉没 {format_duration_ms(task_sunk_ms)}；"
                    "目标：消除 >30m 单体 Task 断连归零。"
                ),
                evidence=task_ev,
            )
        )

    provider_fail_ms = sum(x.sunk_ms for x in cancel_turns if "Provider 报错" in x.bucket)
    if rel_cnt >= 5 or provider_fail_ms >= 900000:
        rel_evs: List[_st.ForensicEvidenceItem] = []
        for ex in (
            (deliv_err["examples"][:3] if deliv_err else [])
            + (drop_err["examples"][:3] if drop_err else [])
        )[:5]:
            rel_evs.append(
                _st.ForensicEvidenceItem(
                    tab_id=str(ex.get("tab_id", "")),
                    session_title=str(ex.get("session_title", "")),
                    provider=str(ex.get("provider", "unknown")),
                    turn_id=str(ex.get("turn_id", "")),
                    metric=str(ex.get("provider", "unknown")),
                    snippet=str(ex.get("error", "")),
                )
            )
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="harden-provider-delivery-and-watchdog",
                priority="high" if (rel_cnt >= 20 or provider_fail_ms >= 3600000) else "medium",
                category="Hub 与 Provider 稳定性",
                title="排查 Hub→MASO 投递失败与静默中断，补齐透传错误原因、退避重试与告警",
                impact_ms=provider_fail_ms,
                estimated_save_ms=int(provider_fail_ms * 0.60),
                occurrence_count=rel_cnt,
                why=(
                    f"共捕获 {rel_cnt} 次投递/Runtime 中断事件，Provider 报错导致沉没 "
                    f"{format_duration_ms(provider_fail_ms)}；且 runtime/input.py 当前吞掉了底层异常类型。"
                ),
                concrete_fix=(
                    "1) 在 `runtime/input.py` 投递失败 ERROR 事件中透传脱敏后的 `error_class` / `error_detail`。\n"
                    "2) 在 `maso_http.py` 针对幂等 GET/health 探针与可安全重试的瞬态连接错增加有界退避重试；"
                    "对连续失败的 scheduled/Dot wake 触发早退与告警。"
                ),
                verification=(
                    f"当前基线：{rel_cnt} 次投递/中断错，沉没 {format_duration_ms(provider_fail_ms)}；"
                    "目标：投递失败率与静默沉没减半。"
                ),
                evidence=rel_evs,
            )
        )

    if search_timeout_cnt >= 3 and st_cl is not None:
        st_ms = int(st_cl["total_ms"])
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="add-rgignore-cursorignore",
                priority="high" if search_timeout_cnt >= 10 else "medium",
                category="环境与忽略配置",
                title="配置 .cursorignore / .rgignore 屏蔽 outputs 与大产物目录，根治 25s 搜索超时",
                impact_ms=st_ms,
                estimated_save_ms=int(st_ms * 0.95),
                occurrence_count=search_timeout_cnt,
                why=(
                    f"Glob/Grep 触发 {search_timeout_cnt} 次 25s 硬超时（直接浪费 "
                    f"{format_duration_ms(st_ms)}），源于跨 HDFS 符号链接与 outputs/ 大目录扫描。"
                ),
                concrete_fix=(
                    "在工作区根目录配置 `.rgignore` 与 `.cursorignore` 屏蔽 `outputs/`、`artifacts/`、"
                    "`build/`、`.venv/`、HDFS 符号链接及 `*.pt/*.bin/*.cubin/*.log/*.jsonl`。"
                ),
                verification=f"当前基线：{search_timeout_cnt} 次 25s 超时；目标：0 次。",
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=ex.tab_id,
                        session_title=ex.session_title,
                        provider=ex.provider,
                        turn_id=ex.turn_id,
                        metric=f"{format_duration_ms(ex.duration_ms)} ({ex.tool})",
                        snippet=f"target={ex.cmd} -> {ex.error}",
                    )
                    for ex in st_cl["examples"][:6]
                ],
            )
        )

    if env_err_cnt >= 15:
        env_exs = (
            (py_cl["examples"][:3] if py_cl else []) + (path_cl["examples"][:3] if path_cl else [])
        )[:6]
        env_total_ms = env_err_ms + env_err_cnt * 10000
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="preflight-venv-and-cwd",
                priority="medium",
                category="环境与忽略配置",
                title="固化仓库 Python 解释器路径与工作目录检查，减少盲试脚本报错",
                impact_ms=env_total_ms,
                estimated_save_ms=int(env_total_ms * 0.55),
                occurrence_count=env_err_cnt,
                why=(
                    f"累计 {env_err_cnt} 次调用因 Python 缺模块/Traceback 或错误 cwd/路径失败，"
                    f"直接耗时 {format_duration_ms(env_err_ms)} 并引发修复重试。"
                ),
                concrete_fix=(
                    "在项目 AGENTS.md 顶部固化 `.venv/bin/python` 路径与仓库根目录检查，"
                    "复杂数据脚本先打印输入 schema 再写处理逻辑。"
                ),
                verification=f"当前基线：{env_err_cnt} 次环境/路径错；目标下降 >= 50%。",
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=ex.tab_id,
                        session_title=ex.session_title,
                        provider=ex.provider,
                        turn_id=ex.turn_id,
                        metric=f"{format_duration_ms(ex.duration_ms)} ({ex.provider}/{ex.tool})",
                        snippet=f"{ex.error} | cmd={ex.cmd[:90]}",
                    )
                    for ex in env_exs
                ],
            )
        )

    if maso_js_cnt >= 5 and js_cl is not None:
        est_js_ms = maso_js_cnt * 15000 + int(js_cl["total_ms"])
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="fix-maso-exec-data-payloads",
                priority="medium",
                category="Prompt 与 Skill 约束",
                title="MASO Code Mode 含反引号/多行文本一律走 data 数组，消除 JS 语法重试",
                impact_ms=est_js_ms,
                estimated_save_ms=int(est_js_ms * 0.90),
                occurrence_count=maso_js_cnt,
                why=(
                    f"MASO `exec` 出现 {maso_js_cnt} 次 JS SyntaxError（反引号/${'{...}'} 转义），"
                    f"每次迫使模型多走 1 轮 LLM 往返（估算浪费 ~{format_duration_ms(est_js_ms)}）。"
                ),
                concrete_fix=(
                    "在 MASO 系统指令与高频 Skill 中强制：含反引号/多行脚本的文本一律放入 "
                    "`exec({code, data: [{name, content}]})` 并通过 `DATA[name]` 引用。"
                ),
                verification=f"当前基线：{maso_js_cnt} 次 JS SyntaxError；目标：< 5 次/7d。",
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=ex.tab_id,
                        session_title=ex.session_title,
                        provider=ex.provider,
                        turn_id=ex.turn_id,
                        metric="SyntaxError (+1 LLM step)",
                        snippet=f"{ex.error} | {ex.cmd[:90]}",
                    )
                    for ex in js_cl["examples"][:5]
                ],
            )
        )

    playbooks.sort(key=lambda x: -x.estimated_save_ms)
    for idx, pb in enumerate(playbooks, start=1):
        pb.rank = idx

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
