"""Read-only Agent execution timing and system bottleneck analysis engine.

Reuses Claude Hub's existing SQLite ``stream_events`` and durable documents
(``tabs.json``, ``subagents.json``, ``goal_runs.json``, ``workspaces/*/state.json``)
without mutating runtime state or altering event ingestion.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterator, List, Literal, Optional, Sequence, Set, Tuple

from ..models.agent_stream import normalize_provider_usage
from ..models.schema_domains import session_timing as _st
from .local_storage import connection, storage_location, unpack
from .runtime_isolation import resolve_runtime_home, resolve_state_root
from .session_timing_diagnosis import compute_latency_stats
from .token_usage_helpers import _parse_iso_dt, _session_id_from_stream_name

ToolCategory = Literal["shell", "file", "external", "subagent", "approval"]

_APPROVAL_TOOLS = frozenset(
    {"askuserquestion", "askquestion", "ask_question", "request_user_input", "ask_user"}
)
_SUBAGENT_TOOLS = frozenset(
    {
        "task",
        "fork",
        "spawnagent",
        "spawn_agent",
        "queryagent",
        "query_agent",
        "sendinput",
        "send_input",
        "sendmessage",
        "send_message",
        "killagent",
        "kill_agent",
        "agent",
        "wait_agent",
        "waitagent",
    }
)
_FILE_TOOLS = frozenset(
    {
        "read",
        "read_file",
        "edit",
        "edit_file",
        "write",
        "write_file",
        "strreplace",
        "str_replace",
        "multiedit",
        "multi_edit",
        "notebookedit",
        "notebook_edit",
        "grep",
        "glob",
        "ls",
        "list_dir",
        "find",
        "delete",
        "delete_file",
        "file_search",
        "codebase_search",
        "apply_patch",
        "applypatch",
    }
)
_SHELL_TOOLS = frozenset(
    {
        "exec",
        "bash",
        "shell",
        "exec_command",
        "run_command",
        "terminal",
        "run_terminal_cmd",
        "command",
        "python",
        "code_execution",
    }
)
_AUTOMATED_ORIGINS = frozenset({"scheduled_task", "workspace", "goal", "restart_continuation"})
_QUICK_STEER_GAP_MS = 15_000
_DEFAULT_IDLE_THRESHOLD_S = 1800

_STREAM_PARSED_CACHE: Dict[
    Tuple[str, str, int, FrozenSet[str]], Tuple[int, int, "_ParsedStream"]
] = {}
_STREAM_CACHE_MAX = 512

_KNOWN_OBSERVABILITY_GAPS: Tuple[str, ...] = (
    "Provider-internal LLM queue vs prompt-prefill vs token-decode split is not reported by providers; "
    "MASO/Antigravity chunked thinking folds unstreamed reasoning into llm_wait_ms (llm_total_ms is exact).",
    "Edit-and-resend truncates superseded turns from stream_events without a tombstone audit record.",
    "Browser client telemetry (composer typing, tab focus, read timestamps) and Voice journal timestamps "
    "are not persisted, so human typing/reading is intentionally not estimated.",
)


def classify_tool_category(tool_name: str) -> ToolCategory:
    """Deterministically map a tool name into a timing phase bucket."""
    norm = tool_name.strip().lower()
    if norm in _APPROVAL_TOOLS:
        return "approval"
    if norm in _SUBAGENT_TOOLS:
        return "subagent"
    if norm in _FILE_TOOLS:
        return "file"
    if norm in _SHELL_TOOLS:
        return "shell"
    return "external"


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _resolve_active_state_root() -> Path:
    wm = sys.modules.get("claude_hub.services.workspace_manager")
    sr = getattr(wm, "STATE_ROOT", None) if wm is not None else None
    return sr if isinstance(sr, Path) else resolve_state_root()


@contextmanager
def _open_db(db_path: Optional[Path]) -> Iterator[Tuple[Optional[sqlite3.Connection], str]]:
    """Open either an explicit read-only SQLite file or the active runtime SQLite DB."""
    if db_path is not None:
        resolved = db_path.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"SQLite database not found: {resolved}")
        conn = sqlite3.connect(
            f"file:{resolved}?mode=ro", uri=True, timeout=30, isolation_level=None
        )
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            yield conn, str(resolved)
        finally:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            conn.close()
        return

    anchor = resolve_runtime_home() / "tabs.json"
    db_file, _ = storage_location(anchor)
    if not db_file.is_file():
        yield None, str(db_file)
        return
    resolved = db_file.resolve()
    try:
        ro_conn = sqlite3.connect(
            f"file:{resolved}?mode=ro", uri=True, timeout=30, isolation_level=None
        )
        ro_conn.execute("PRAGMA query_only=ON")
        ro_conn.execute("BEGIN")
    except sqlite3.OperationalError:
        with connection(anchor) as conn:
            yield conn, str(resolved)
        return
    try:
        yield ro_conn, str(resolved)
    finally:
        try:
            ro_conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        ro_conn.close()


def _read_doc_rows_prefix(
    db: sqlite3.Connection, doc_name: str, key_prefix: str
) -> List[Tuple[str, Any]]:
    """Selectively unpack rows from one SQLite document by JSON key prefix."""
    out: List[Tuple[str, Any]] = []
    try:
        rows = db.execute(
            "SELECT key, body FROM document_rows WHERE name = ? AND key LIKE ?",
            (doc_name, f"{key_prefix}%"),
        ).fetchall()
    except sqlite3.Error:
        return out
    for key, body in rows:
        try:
            out.append((str(key), unpack(body, b"")))
        except Exception:
            continue
    return out


@dataclass
class _HubMeta:
    tabs: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    subagents_by_id: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    subagents_by_tab: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    child_tabs_by_parent: Dict[str, List[str]] = field(default_factory=dict)
    goals_by_tab: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    workspace_names: Dict[str, str] = field(default_factory=dict)
    workspace_paths: Dict[str, str] = field(default_factory=dict)
    sessions_by_id: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    tasks_by_id: Dict[str, Dict[str, Any]] = field(default_factory=dict)


def _active_ws_doc_prefix() -> str:
    _, probe_name = storage_location(resolve_state_root() / "_probe")
    return probe_name[: -len("_probe")]


def resolve_turn_origin_from_event(ev: Dict[str, Any]) -> Tuple[str, bool, Optional[str]]:
    """Canonical turn origin/model extractor shared across overview, session, and forensics."""
    payload = _as_dict(ev.get("payload"))
    meta = _as_dict(payload.get("metadata") or ev.get("metadata"))
    origin = "unknown"
    model: Optional[str] = None
    raw_origin = meta.get("origin") or meta.get("source")
    if isinstance(raw_origin, str) and raw_origin.strip():
        origin = raw_origin.strip()
    hm = meta.get("hub_message")
    if isinstance(hm, dict) and hm.get("actor") == "voice companion":
        origin = "voice_companion"
    elif origin == "unknown" and isinstance(meta.get("scheduled_task_id"), str):
        origin = "scheduled_task"
    if isinstance(meta.get("model"), str) and meta["model"].strip():
        model = meta["model"].strip()
    return origin, origin not in _AUTOMATED_ORIGINS, model


def _load_hub_meta(db: Optional[sqlite3.Connection], *, explicit_db_path: bool = False) -> _HubMeta:
    meta = _HubMeta()
    if db is None:
        return meta

    # Tabs
    for _, val in _read_doc_rows_prefix(db, "tabs.json", '["tabs",'):
        if isinstance(val, dict) and isinstance(val.get("id"), str):
            tid = val["id"]
            meta.tabs[tid] = val
            parent = val.get("parent_tab_id")
            if isinstance(parent, str) and parent:
                meta.child_tabs_by_parent.setdefault(parent, []).append(tid)

    # Subagents (active + archived_lineage)
    for prefix in ('["subagents",', '["archived_lineage",'):
        for _, val in _read_doc_rows_prefix(db, "subagents.json", prefix):
            if not isinstance(val, dict):
                continue
            sa_id = val.get("id")
            if isinstance(sa_id, str) and sa_id:
                meta.subagents_by_id.setdefault(sa_id, val)
            tid = val.get("tab_id")
            if isinstance(tid, str) and tid:
                meta.subagents_by_tab.setdefault(tid, val)
                parent = val.get("parent_tab_id")
                if isinstance(parent, str) and parent:
                    lst = meta.child_tabs_by_parent.setdefault(parent, [])
                    if tid not in lst:
                        lst.append(tid)

    # Goal runs
    for _, val in _read_doc_rows_prefix(db, "goal_runs.json", '["goals",'):
        if isinstance(val, dict) and isinstance(val.get("tab_id"), str):
            meta.goals_by_tab.setdefault(val["tab_id"], []).append(val)

    # Workspace names, paths, managed sessions, and tasks (scoped to active state root unless explicit --db-path)
    ws_prefix = "" if explicit_db_path else _active_ws_doc_prefix()
    try:
        ws_docs = [
            str(r[0])
            for r in db.execute(
                "SELECT name FROM documents WHERE name LIKE '%/state.json' "
                "OR name LIKE '%/index.json' OR name LIKE '%/workspaces.json'"
            ).fetchall()
            if not ws_prefix or str(r[0]).startswith(ws_prefix)
        ]
    except sqlite3.Error:
        ws_docs = []

    for doc_name in ws_docs:
        if doc_name.endswith("index.json") or doc_name.endswith("workspaces.json"):
            for _, val in _read_doc_rows_prefix(db, doc_name, '["workspaces",'):
                if isinstance(val, dict) and isinstance(val.get("id"), str):
                    wid = val["id"]
                    ws_name = str(val.get("name") or val.get("path") or wid)
                    meta.workspace_names[wid] = ws_name
                    if isinstance(val.get("path"), str) and val["path"].strip():
                        meta.workspace_paths[wid] = val["path"].strip()
            continue
        # Extract workspace_id from workspaces/<id>/state.json
        parts = doc_name.split("/")
        ws_id = parts[-2] if len(parts) >= 2 else ""
        for _, val in _read_doc_rows_prefix(db, doc_name, '["sessions",'):
            if isinstance(val, dict) and isinstance(val.get("id"), str):
                entry = dict(val)
                if ws_id and not entry.get("workspace_id"):
                    entry["workspace_id"] = ws_id
                meta.sessions_by_id[val["id"]] = entry
        for _, val in _read_doc_rows_prefix(db, doc_name, '["tasks",'):
            if isinstance(val, dict) and isinstance(val.get("id"), str):
                entry = dict(val)
                if ws_id and not entry.get("workspace_id"):
                    entry["workspace_id"] = ws_id
                meta.tasks_by_id[val["id"]] = entry
        ws_fields: Dict[str, Any] = {}
        for key_str, val in _read_doc_rows_prefix(db, doc_name, '["workspace",'):
            try:
                parsed_k = json.loads(key_str)
                if (
                    isinstance(parsed_k, list)
                    and len(parsed_k) >= 2
                    and isinstance(parsed_k[1], str)
                ):
                    ws_fields[parsed_k[1]] = val
            except Exception:
                continue
        if isinstance(ws_fields.get("id"), str):
            wid = ws_fields["id"]
            meta.workspace_names.setdefault(
                wid,
                str(ws_fields.get("name") or ws_fields.get("path") or wid),
            )
            if isinstance(ws_fields.get("path"), str) and ws_fields["path"].strip():
                meta.workspace_paths.setdefault(wid, ws_fields["path"].strip())

    return meta


@dataclass
class _ToolSample:
    name: str
    category: ToolCategory
    duration_ms: int
    failed: bool


@dataclass
class _ParsedStream:
    stream_name: str
    session_id: str
    tab_id: Optional[str]
    provider: str
    turns: List[_st.TurnTimingRecord]
    step_waits_by_turn: Dict[str, List[int]]
    tool_samples_by_turn: Dict[str, List[_ToolSample]]
    native_subthreads: Dict[str, Tuple[str, int, int]]  # thread_id -> (provider, wall_ms, errors)
    turnless_events: int
    non_monotonic_clamped: int
    unclosed_turns: int
    unmatched_tool_starts: int
    unmatched_tool_completions: int
    unmatched_approvals: int
    first_event_at: Optional[datetime]
    last_event_at: Optional[datetime]


def _extract_event_rows_optimized(
    db: sqlite3.Connection, stream_id: int, dictionary: bytes
) -> List[Dict[str, Any]]:
    """Fetch and unpack stream events, skipping redundant interior delta chunks.

    For contiguous runs of >2 ``thinking_delta`` or ``text_delta`` events sharing
    the same ``turn_id`` where both boundary events belong to the main thread,
    the intermediate timestamps telescope identically in the main-thread MECE state
    machine. All tool, status, approval, error, and turn boundary events are
    unpacked verbatim.
    """
    raw_rows = db.execute(
        "SELECT sequence, turn_id, kind, body FROM stream_events WHERE name = ? ORDER BY sequence ASC",
        (stream_id,),
    ).fetchall()
    events: List[Dict[str, Any]] = []
    n = len(raw_rows)
    i = 0
    while i < n:
        _, tid, kind, body = raw_rows[i]
        if kind in ("thinking_delta", "text_delta"):
            j = i + 1
            while j < n and raw_rows[j][2] == kind and raw_rows[j][1] == tid:
                j += 1
            run_len = j - i
            if run_len <= 2:
                for k in range(i, j):
                    try:
                        ev = unpack(raw_rows[k][3], dictionary)
                        if isinstance(ev, dict):
                            events.append(ev)
                    except Exception:
                        pass
            else:
                first_ev: Optional[Dict[str, Any]] = None
                last_ev: Optional[Dict[str, Any]] = None
                try:
                    cand_first = unpack(raw_rows[i][3], dictionary)
                    if isinstance(cand_first, dict):
                        first_ev = cand_first
                except Exception:
                    pass
                try:
                    cand_last = unpack(raw_rows[j - 1][3], dictionary)
                    if isinstance(cand_last, dict):
                        last_ev = cand_last
                except Exception:
                    pass
                first_sub = bool(
                    first_ev
                    and isinstance(first_ev.get("payload"), dict)
                    and first_ev["payload"].get("subagent_thread")
                )
                last_sub = bool(
                    last_ev
                    and isinstance(last_ev.get("payload"), dict)
                    and last_ev["payload"].get("subagent_thread")
                )
                # Keep first & last event per thread (main "" and each native subagent_thread)
                # so both main-thread telescoping and native_subthreads wall spans remain exact.
                thread_bounds: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
                for k in range(i, j):
                    ev_k: Optional[Dict[str, Any]] = None
                    if k == i:
                        ev_k = first_ev
                    elif k == j - 1:
                        ev_k = last_ev
                    else:
                        try:
                            cand_k = unpack(raw_rows[k][3], dictionary)
                            if isinstance(cand_k, dict):
                                ev_k = cand_k
                        except Exception:
                            ev_k = None
                    if ev_k is None:
                        continue
                    pl_k = ev_k.get("payload")
                    th_key = (
                        str(pl_k.get("subagent_thread") or "") if isinstance(pl_k, dict) else ""
                    )
                    bucket = thread_bounds.get(th_key)
                    if bucket is None:
                        thread_bounds[th_key] = [(k, ev_k)]
                    elif len(bucket) == 1:
                        bucket.append((k, ev_k))
                    else:
                        bucket[1] = (k, ev_k)
                kept_pairs = sorted(
                    (pair for bucket in thread_bounds.values() for pair in bucket),
                    key=lambda item: item[0],
                )
                for _, kept_ev in kept_pairs:
                    events.append(kept_ev)
            i = j
        else:
            try:
                ev = unpack(body, dictionary)
                if isinstance(ev, dict):
                    events.append(ev)
            except Exception:
                pass
            i += 1
    return events


def _parse_events_into_stream(
    stream_name: str,
    session_id: str,
    events: Sequence[Dict[str, Any]],
    *,
    idle_threshold_seconds: int = _DEFAULT_IDLE_THRESHOLD_S,
    goal_review_steer_ids: Optional[Set[str]] = None,
) -> _ParsedStream:
    """Run the exact MECE intra-turn timing state machine over normalized events."""
    tab_id: Optional[str] = None
    provider = "unknown"
    turnless = 0
    by_turn: Dict[str, List[Dict[str, Any]]] = {}
    turn_order: List[str] = []

    for ev in events:
        if tab_id is None and isinstance(ev.get("tab_id"), str) and ev["tab_id"]:
            tab_id = ev["tab_id"]
        if provider == "unknown" and isinstance(ev.get("agent_type"), str) and ev["agent_type"]:
            provider = ev["agent_type"]
        tid = ev.get("turn_id")
        if not isinstance(tid, str) or not tid:
            turnless += 1
            continue
        if tid not in by_turn:
            turn_order.append(tid)
            by_turn[tid] = []
        by_turn[tid].append(ev)

    if tab_id is None and session_id.startswith("terminal-tab-"):
        tab_id = session_id[len("terminal-tab-") :]

    turns: List[_st.TurnTimingRecord] = []
    step_waits_by_turn: Dict[str, List[int]] = {}
    tool_samples_by_turn: Dict[str, List[_ToolSample]] = {}
    # Accumulate native subagent active span per-turn so multi-turn idle gaps do not inflate duration.
    native_subthread_totals: Dict[str, Tuple[str, int, int]] = {}
    non_monotonic_total = 0
    unclosed_turns = 0
    unmatched_tool_starts = 0
    unmatched_tool_completions = 0
    unmatched_approvals = 0
    first_dt: Optional[datetime] = None
    last_dt: Optional[datetime] = None

    steer_ids = goal_review_steer_ids or set()
    prev_turn_end: Optional[datetime] = None

    for tid in turn_order:
        t_evs = by_turn[tid]
        dated: List[Tuple[datetime, Dict[str, Any]]] = []
        for ev in t_evs:
            dt = _parse_iso_dt(ev.get("created_at"))
            if dt is not None:
                dated.append((dt, ev))
        if not dated:
            continue

        # Stop turn boundary at its terminal turn_completed so retroactive post-turn
        # events (e.g., approval_resolved appended hours later when a follow-up answer
        # turn resolves an older question) never stretch Agent active execution time.
        terminal_idx: Optional[int] = None
        for d_idx, (_, d_ev) in enumerate(dated):
            if d_ev.get("type") == "turn_completed":
                terminal_idx = d_idx
                break
        turn_dated = dated[: terminal_idx + 1] if terminal_idx is not None else dated

        t0 = turn_dated[0][0]
        if first_dt is None or t0 < first_dt:
            first_dt = t0

        # Clamp timestamps monotonically in integer ms relative to t0
        rel_events: List[Tuple[int, datetime, Dict[str, Any]]] = []
        prev_ms = 0
        for dt, ev in turn_dated:
            raw_ms = int(round((dt - t0).total_seconds() * 1000))
            if raw_ms < prev_ms:
                non_monotonic_total += 1
                clamped_ms = prev_ms
            else:
                clamped_ms = raw_ms
            prev_ms = clamped_ms
            rel_events.append((clamped_ms, dt, ev))

        t_end_dt = max(turn_dated[-1][0], t0 + timedelta(milliseconds=prev_ms))
        if last_dt is None or t_end_dt > last_dt:
            last_dt = t_end_dt

        # Extract turn metadata
        turn_provider = provider
        turn_model: Optional[str] = None
        origin = "unknown"
        is_human_origin = True
        mode: Optional[str] = None
        turn_status = "running"
        stop_reason: Optional[str] = None
        is_closed = False
        steered_flag = False
        delivery_issue = False
        usage_norm: Optional[Dict[str, Any]] = None

        for _, _, ev in rel_events:
            at = ev.get("agent_type")
            if isinstance(at, str) and at:
                turn_provider = at
            kind = ev.get("type")
            payload = _as_dict(ev.get("payload"))
            if kind == "turn_started":
                if isinstance(payload.get("mode"), str):
                    mode = payload["mode"]
                origin, is_human_origin, start_model = resolve_turn_origin_from_event(ev)
                if start_model:
                    turn_model = start_model
            elif kind == "turn_completed":
                is_closed = True
                if isinstance(payload.get("status"), str):
                    turn_status = payload["status"]
                if isinstance(payload.get("stop_reason"), str):
                    stop_reason = payload["stop_reason"]
                if isinstance(payload.get("model"), str) and payload["model"].strip():
                    turn_model = payload["model"].strip()
                if payload.get("steered") is True:
                    steered_flag = True
                if (
                    payload.get("delivery_rejected") is True
                    or payload.get("delivery_uncertain") is True
                ):
                    delivery_issue = True
                raw_usage = payload.get("usage")
                if isinstance(raw_usage, dict):
                    usage_norm = normalize_provider_usage(raw_usage, turn_provider)
                    if (
                        turn_model is None
                        and usage_norm
                        and isinstance(usage_norm.get("model"), str)
                    ):
                        turn_model = usage_norm["model"]

        if not is_closed:
            unclosed_turns += 1

        # Partition main-thread vs native-subthread events
        main_events: List[Tuple[int, Dict[str, Any]]] = []
        turn_subthreads: Set[str] = set()
        turn_sub_bounds: Dict[str, Tuple[datetime, datetime, int]] = {}
        for rel_ms, dt, ev in rel_events:
            payload = _as_dict(ev.get("payload"))
            sub_id = payload.get("subagent_thread")
            kind = ev.get("type")
            if isinstance(sub_id, str) and sub_id and kind != "status":
                turn_subthreads.add(sub_id)
                err_inc = (
                    1
                    if (
                        kind == "error"
                        or (kind == "tool_call_completed" and payload.get("status") == "failed")
                    )
                    else 0
                )
                prev_b = turn_sub_bounds.get(sub_id)
                if prev_b is None:
                    turn_sub_bounds[sub_id] = (dt, dt, err_inc)
                else:
                    turn_sub_bounds[sub_id] = (
                        min(prev_b[0], dt),
                        max(prev_b[1], dt),
                        prev_b[2] + err_inc,
                    )
                continue
            main_events.append((rel_ms, ev))
        for sub_id, (s_start, s_end, s_errs) in turn_sub_bounds.items():
            s_dur = max(0, int(round((s_end - s_start).total_seconds() * 1000)))
            prev_t = native_subthread_totals.get(sub_id)
            if prev_t is None:
                native_subthread_totals[sub_id] = (turn_provider, s_dur, s_errs)
            else:
                native_subthread_totals[sub_id] = (
                    prev_t[0],
                    prev_t[1] + s_dur,
                    prev_t[2] + s_errs,
                )

        # Exact MECE state machine over main_events
        llm_wait_ms = 0
        llm_thinking_ms = 0
        llm_output_ms = 0
        tool_shell_ms = 0
        tool_file_ms = 0
        tool_external_ms = 0
        subagent_wait_ms = 0
        context_condense_ms = 0
        retry_reconnect_ms = 0
        unattributed_ms = 0
        human_approval_wait_ms = 0

        # Explicit approval_required spans stay open until approval_resolved (even if
        # Cursor's AskQuestion tool emits an immediate tool_call_completed(failed)).
        open_explicit_approvals: Dict[str, Tuple[str, int]] = {}
        open_approvals: Dict[str, Tuple[str, int]] = {}
        open_tools: Dict[str, Tuple[str, ToolCategory, int]] = {}
        open_tools_anon: List[Tuple[str, ToolCategory, int]] = []
        open_condensing = False
        open_reconnecting = False
        open_subagent_status = False
        open_codex_thinking = False
        post_error_state = False
        llm_substate: Literal["waiting", "thinking", "output"] = "waiting"

        step_wait_origin_ms = main_events[0][0] if main_events else 0
        step_waiting_active = True
        step_waits: List[int] = []
        ttft_ms: Optional[int] = None

        turn_tool_samples: List[_ToolSample] = []
        tool_calls_count = 0
        tool_failed_count = 0
        tool_cumulative_ms = 0
        tool_failed_ms = 0
        condense_count = 0
        reconnect_attempts = 0
        error_count = 0
        error_samples: List[str] = []
        approval_count = 0

        prev_e_ms = main_events[0][0] if main_events else 0

        for idx, (e_ms, ev) in enumerate(main_events):
            dt_ms = e_ms - prev_e_ms
            if idx > 0 and dt_ms > 0:
                if open_explicit_approvals or open_approvals:
                    human_approval_wait_ms += dt_ms
                elif open_reconnecting or post_error_state:
                    retry_reconnect_ms += dt_ms
                elif open_condensing:
                    context_condense_ms += dt_ms
                elif open_tools or open_tools_anon:
                    cats = {c for _, c, _ in open_tools.values()} | {
                        c for _, c, _ in open_tools_anon
                    }
                    if "shell" in cats:
                        tool_shell_ms += dt_ms
                    elif "external" in cats:
                        tool_external_ms += dt_ms
                    elif "file" in cats:
                        tool_file_ms += dt_ms
                    elif "subagent" in cats:
                        subagent_wait_ms += dt_ms
                    else:
                        tool_external_ms += dt_ms
                elif open_subagent_status:
                    subagent_wait_ms += dt_ms
                else:
                    if llm_substate == "waiting":
                        llm_wait_ms += dt_ms
                    elif llm_substate == "thinking":
                        llm_thinking_ms += dt_ms
                    elif llm_substate == "output":
                        llm_output_ms += dt_ms
                    else:
                        unattributed_ms += dt_ms
            prev_e_ms = e_ms

            kind = ev.get("type")
            payload = _as_dict(ev.get("payload"))
            call_id_raw = ev.get("call_id") or payload.get("tool_call_id")
            call_id = str(call_id_raw) if isinstance(call_id_raw, str) and call_id_raw else None

            if kind == "turn_started":
                llm_substate = "waiting"
                step_wait_origin_ms = e_ms
                step_waiting_active = True
                post_error_state = False
            elif kind == "thinking_delta":
                open_reconnecting = False
                post_error_state = False
                if (
                    step_waiting_active
                    and not open_tools
                    and not open_tools_anon
                    and not open_explicit_approvals
                    and not open_approvals
                ):
                    w = max(0, e_ms - step_wait_origin_ms)
                    step_waits.append(w)
                    if ttft_ms is None:
                        ttft_ms = w
                    step_waiting_active = False
                llm_substate = "thinking"
            elif kind == "text_delta":
                open_reconnecting = False
                post_error_state = False
                if (
                    step_waiting_active
                    and not open_tools
                    and not open_tools_anon
                    and not open_explicit_approvals
                    and not open_approvals
                ):
                    w = max(0, e_ms - step_wait_origin_ms)
                    step_waits.append(w)
                    if ttft_ms is None:
                        ttft_ms = w
                    step_waiting_active = False
                llm_substate = "output"
            elif kind == "approval_required":
                open_reconnecting = False
                post_error_state = False
                akey = call_id or f"appr-{idx}"
                if akey not in open_approvals:
                    approval_count += 1
                open_explicit_approvals[akey] = ("approval_required", e_ms)
            elif kind == "approval_resolved":
                if call_id and call_id in open_explicit_approvals:
                    open_explicit_approvals.pop(call_id, None)
                elif open_explicit_approvals:
                    open_explicit_approvals.pop(next(iter(open_explicit_approvals)), None)
                if call_id and call_id in open_approvals:
                    open_approvals.pop(call_id, None)
                if (
                    not open_explicit_approvals
                    and not open_approvals
                    and not open_tools
                    and not open_tools_anon
                ):
                    llm_substate = "waiting"
                    step_wait_origin_ms = e_ms
                    step_waiting_active = True
            elif kind == "tool_call_started":
                open_reconnecting = False
                post_error_state = False
                t_name = str(payload.get("name") or "unknown_tool")
                t_cat = classify_tool_category(t_name)
                if (
                    step_waiting_active
                    and not open_tools
                    and not open_tools_anon
                    and not open_explicit_approvals
                    and not open_approvals
                ):
                    w = max(0, e_ms - step_wait_origin_ms)
                    step_waits.append(w)
                    if ttft_ms is None:
                        ttft_ms = w
                    step_waiting_active = False
                if t_cat == "approval":
                    if not call_id or call_id not in open_explicit_approvals:
                        approval_count += 1
                    open_approvals[call_id or f"ask-{idx}"] = (t_name, e_ms)
                else:
                    if call_id:
                        open_tools[call_id] = (t_name, t_cat, e_ms)
                    else:
                        open_tools_anon.append((t_name, t_cat, e_ms))
                llm_substate = "waiting"
            elif kind == "tool_call_completed":
                post_error_state = False
                t_name = str(payload.get("name") or "")
                t_status = str(payload.get("status") or "completed").lower()
                is_failed = t_status in ("failed", "error", "timed_out", "timeout")
                matched_entry: Optional[Tuple[str, ToolCategory, int]] = None
                matched_approval_key: Optional[str] = None
                if call_id and call_id in open_approvals:
                    matched_approval_key = call_id
                elif not call_id and t_name and classify_tool_category(t_name) == "approval":
                    matched_approval_key = next(
                        (k for k, (an, _) in open_approvals.items() if an == t_name), None
                    )
                if matched_approval_key is not None:
                    aname, astart = open_approvals.pop(matched_approval_key)
                    dur = max(0, e_ms - astart)
                    turn_tool_samples.append(_ToolSample(aname, "approval", dur, is_failed))
                    if (
                        not open_explicit_approvals
                        and not open_approvals
                        and not open_tools
                        and not open_tools_anon
                    ):
                        llm_substate = "waiting"
                        step_wait_origin_ms = e_ms
                        step_waiting_active = True
                    continue
                if call_id and call_id in open_tools:
                    matched_entry = open_tools.pop(call_id)
                elif open_tools_anon:
                    # FIFO match by name when provider omits call_id
                    match_pos = next(
                        (
                            k
                            for k, item in enumerate(open_tools_anon)
                            if not t_name or item[0] == t_name
                        ),
                        None,
                    )
                    if match_pos is not None:
                        matched_entry = open_tools_anon.pop(match_pos)
                if matched_entry is not None:
                    m_name, m_cat, m_start = matched_entry
                    dur = max(0, e_ms - m_start)
                    tool_calls_count += 1
                    tool_cumulative_ms += dur
                    if is_failed:
                        tool_failed_count += 1
                        tool_failed_ms += dur
                    turn_tool_samples.append(_ToolSample(m_name, m_cat, dur, is_failed))
                else:
                    unmatched_tool_completions += 1
                if (
                    not open_explicit_approvals
                    and not open_tools
                    and not open_tools_anon
                    and not open_approvals
                ):
                    llm_substate = "waiting"
                    step_wait_origin_ms = e_ms
                    step_waiting_active = True
            elif kind == "status":
                st_text = str(payload.get("text") or "")
                st_low = st_text.lower()
                is_sub_status = bool(payload.get("subagent_thread"))
                if "condensing context" in st_low:
                    condense_count += 1
                    if not is_sub_status:
                        open_condensing = True
                elif "context condensed" in st_low or "context condensation failed" in st_low:
                    if not is_sub_status:
                        open_condensing = False
                        if not open_tools and not open_tools_anon and not open_approvals:
                            llm_substate = "waiting"
                            step_wait_origin_ms = e_ms
                            step_waiting_active = True
                elif "reconnecting" in st_low:
                    open_reconnecting = True
                    reconnect_attempts += 1
                elif "connection restored" in st_low:
                    open_reconnecting = False
                elif st_text in ("MASO sub-agent active", "Sub-agent turn active"):
                    open_subagent_status = True
                elif st_text in ("MASO sub-agent completed", "Sub-agent turn completed"):
                    open_subagent_status = False
                    if not open_tools and not open_tools_anon and not open_approvals:
                        llm_substate = "waiting"
                        step_wait_origin_ms = e_ms
                        step_waiting_active = True
                elif st_text == "Thinking…":
                    post_error_state = False
                    open_codex_thinking = True
                    if (
                        step_waiting_active
                        and not open_explicit_approvals
                        and not open_tools
                        and not open_tools_anon
                        and not open_approvals
                    ):
                        w = max(0, e_ms - step_wait_origin_ms)
                        step_waits.append(w)
                        if ttft_ms is None:
                            ttft_ms = w
                        step_waiting_active = False
                    llm_substate = "thinking"
                elif st_text == "Done thinking":
                    open_codex_thinking = False
            elif kind == "error":
                error_count += 1
                post_error_state = True
                msg = str(payload.get("message") or payload.get("error") or "error").strip()
                if msg and len(error_samples) < 3:
                    error_samples.append(msg[:120])
            elif kind == "turn_completed":
                # Account any unclosed tools/approvals cleanly at turn end
                if open_tools or open_tools_anon:
                    for m_name, m_cat, m_start in [*open_tools.values(), *open_tools_anon]:
                        unmatched_tool_starts += 1
                        dur = max(0, e_ms - m_start)
                        tool_calls_count += 1
                        tool_cumulative_ms += dur
                        turn_tool_samples.append(
                            _ToolSample(m_name, m_cat, dur, turn_status != "completed")
                        )
                    open_tools.clear()
                    open_tools_anon.clear()
                if open_explicit_approvals or open_approvals:
                    unmatched_approvals += len(open_explicit_approvals) + len(open_approvals)
                    open_explicit_approvals.clear()
                    open_approvals.clear()
                _ = open_codex_thinking

        # If turn never closed and still has trailing open tools/approvals, record counts
        if not is_closed:
            unmatched_tool_starts += len(open_tools) + len(open_tools_anon)
            unmatched_approvals += len(open_explicit_approvals) + len(open_approvals)

        # If trailing events belonged only to native subthreads after last main event, account exact delta
        turn_wall_ms = prev_ms
        main_span_end_ms = main_events[-1][0] if main_events else 0
        if turn_wall_ms > main_span_end_ms:
            subagent_wait_ms += turn_wall_ms - main_span_end_ms
        if main_events and main_events[0][0] > 0:
            unattributed_ms += main_events[0][0]

        llm_total_ms = llm_wait_ms + llm_thinking_ms + llm_output_ms
        tool_total_ms = tool_shell_ms + tool_file_ms + tool_external_ms
        agent_active_ms = (
            llm_total_ms
            + tool_total_ms
            + subagent_wait_ms
            + context_condense_ms
            + retry_reconnect_ms
            + unattributed_ms
        )
        # Rework attribution (cross-cutting overlay, never added to turn_wall_ms)
        rework_reasons: List[str] = []
        if turn_status == "cancelled":
            rework_reasons.append("turn_cancelled")
        if turn_status == "failed":
            rework_reasons.append("turn_failed")
        if steered_flag:
            rework_reasons.append("turn_steered")
        if delivery_issue:
            rework_reasons.append("delivery_issue")
        if origin == "restart_continuation":
            rework_reasons.append("restart_continuation")
        if tid in steer_ids:
            rework_reasons.append("goal_review_steer")
        if error_count > 0 and "turn_failed" not in rework_reasons:
            rework_reasons.append("error_recovered")

        is_wasted_turn = any(
            r in rework_reasons
            for r in ("turn_cancelled", "turn_failed", "turn_steered", "delivery_issue")
        )
        is_rework = bool(rework_reasons)
        # Turn-level wasted time stays orthogonal to tool_failed_ms on completed turns.
        rework_agent_ms = agent_active_ms if is_wasted_turn else 0

        phases = _st.PhaseBreakdownMs(
            llm_wait_ms=llm_wait_ms,
            llm_thinking_ms=llm_thinking_ms,
            llm_output_ms=llm_output_ms,
            llm_total_ms=llm_total_ms,
            tool_shell_ms=tool_shell_ms,
            tool_file_ms=tool_file_ms,
            tool_external_ms=tool_external_ms,
            tool_total_ms=tool_total_ms,
            subagent_wait_ms=subagent_wait_ms,
            context_condense_ms=context_condense_ms,
            retry_reconnect_ms=retry_reconnect_ms,
            unattributed_overhead_ms=unattributed_ms,
            agent_active_ms=agent_active_ms,
            human_approval_wait_ms=human_approval_wait_ms,
            turn_wall_ms=agent_active_ms + human_approval_wait_ms,
            tool_cumulative_ms=tool_cumulative_ms,
            tool_failed_ms=tool_failed_ms,
            rework_agent_ms=rework_agent_ms,
        )

        # Inter-turn gap classification (boundary signal only)
        gap_ms: Optional[int] = None
        gap_kind: Optional[
            Literal["active_inter_turn", "idle_boundary", "automated", "quick_steer"]
        ] = None
        if prev_turn_end is not None:
            raw_gap = int(round((t0 - prev_turn_end).total_seconds() * 1000))
            if raw_gap >= 0:
                gap_ms = raw_gap
                if not is_human_origin:
                    gap_kind = "automated"
                elif turns and turns[-1].status == "cancelled" and raw_gap <= _QUICK_STEER_GAP_MS:
                    gap_kind = "quick_steer"
                    if "superseded_by_quick_steer" not in turns[-1].rework_reasons:
                        turns[-1].rework_reasons.append("superseded_by_quick_steer")
                        turns[-1].is_rework = True
                elif raw_gap > idle_threshold_seconds * 1000:
                    gap_kind = "idle_boundary"
                else:
                    gap_kind = "active_inter_turn"
        prev_turn_end = t_end_dt

        llm_steps = len(step_waits)
        avg_sw = int(round(sum(step_waits) / llm_steps)) if llm_steps > 0 else 0
        max_sw = max(step_waits) if step_waits else 0
        step_waits_by_turn[tid] = step_waits
        tool_samples_by_turn[tid] = turn_tool_samples

        tool_par = (
            round(tool_cumulative_ms / tool_total_ms, 2)
            if tool_total_ms > 0 and tool_cumulative_ms > 0
            else 1.0
        )
        tools_per_step = round(tool_calls_count / llm_steps, 2) if llm_steps > 0 else 0.0

        inp_tok = int(usage_norm.get("input", 0)) if usage_norm else 0
        cached_tok = int(usage_norm.get("cached", 0)) if usage_norm else 0
        out_tok = int(usage_norm.get("output", 0)) if usage_norm else 0
        reas_tok = int(usage_norm.get("reasoning", 0)) if usage_norm else 0
        cache_rate = round(cached_tok / inp_tok, 4) if inp_tok > 0 else None
        stream_ms = llm_thinking_ms + llm_output_ms
        eff_tps = (
            round(out_tok / (stream_ms / 1000.0), 1) if (out_tok > 0 and stream_ms >= 200) else None
        )

        turns.append(
            _st.TurnTimingRecord(
                turn_id=tid,
                session_id=session_id,
                tab_id=tab_id,
                provider=turn_provider,
                model=turn_model,
                origin=origin,
                is_human_origin=is_human_origin,
                mode=mode,
                status=turn_status,
                stop_reason=stop_reason,
                is_closed=is_closed,
                started_at=t0.isoformat().replace("+00:00", "Z"),
                ended_at=t_end_dt.isoformat().replace("+00:00", "Z"),
                gap_from_prev_turn_ms=gap_ms,
                gap_kind=gap_kind,
                phases=phases,
                ttft_ms=ttft_ms,
                llm_steps=llm_steps,
                avg_step_wait_ms=avg_sw,
                max_step_wait_ms=max_sw,
                tool_calls=tool_calls_count,
                tool_failed_calls=tool_failed_count,
                tool_parallelism=tool_par,
                tools_per_llm_step=tools_per_step,
                condense_count=condense_count,
                reconnect_attempts=reconnect_attempts,
                error_count=error_count,
                error_samples=error_samples,
                approval_count=approval_count,
                native_subthread_count=len(turn_subthreads),
                is_rework=is_rework,
                rework_reasons=rework_reasons,
                input_tokens=inp_tok,
                cached_tokens=cached_tok,
                output_tokens=out_tok,
                reasoning_tokens=reas_tok,
                cache_hit_rate=cache_rate,
                effective_output_tps=eff_tps,
            )
        )

    native_subthreads = native_subthread_totals

    return _ParsedStream(
        stream_name=stream_name,
        session_id=session_id,
        tab_id=tab_id,
        provider=provider,
        turns=turns,
        step_waits_by_turn=step_waits_by_turn,
        tool_samples_by_turn=tool_samples_by_turn,
        native_subthreads=native_subthreads,
        turnless_events=turnless,
        non_monotonic_clamped=non_monotonic_total,
        unclosed_turns=unclosed_turns,
        unmatched_tool_starts=unmatched_tool_starts,
        unmatched_tool_completions=unmatched_tool_completions,
        unmatched_approvals=unmatched_approvals,
        first_event_at=first_dt,
        last_event_at=last_dt,
    )


def _sum_phases(items: Sequence[_st.PhaseBreakdownMs]) -> _st.PhaseBreakdownMs:
    if not items:
        return _st.PhaseBreakdownMs()
    llm_wait = sum(p.llm_wait_ms for p in items)
    llm_think = sum(p.llm_thinking_ms for p in items)
    llm_out = sum(p.llm_output_ms for p in items)
    tool_shell = sum(p.tool_shell_ms for p in items)
    tool_file = sum(p.tool_file_ms for p in items)
    tool_ext = sum(p.tool_external_ms for p in items)
    sub_wait = sum(p.subagent_wait_ms for p in items)
    condense = sum(p.context_condense_ms for p in items)
    retry = sum(p.retry_reconnect_ms for p in items)
    unattr = sum(p.unattributed_overhead_ms for p in items)
    approval = sum(p.human_approval_wait_ms for p in items)
    llm_total = llm_wait + llm_think + llm_out
    tool_total = tool_shell + tool_file + tool_ext
    active = llm_total + tool_total + sub_wait + condense + retry + unattr
    return _st.PhaseBreakdownMs(
        llm_wait_ms=llm_wait,
        llm_thinking_ms=llm_think,
        llm_output_ms=llm_out,
        llm_total_ms=llm_total,
        tool_shell_ms=tool_shell,
        tool_file_ms=tool_file,
        tool_external_ms=tool_ext,
        tool_total_ms=tool_total,
        subagent_wait_ms=sub_wait,
        context_condense_ms=condense,
        retry_reconnect_ms=retry,
        unattributed_overhead_ms=unattr,
        agent_active_ms=active,
        human_approval_wait_ms=approval,
        turn_wall_ms=active + approval,
        tool_cumulative_ms=sum(p.tool_cumulative_ms for p in items),
        tool_failed_ms=sum(p.tool_failed_ms for p in items),
        rework_agent_ms=sum(p.rework_agent_ms for p in items),
    )


def _aggregate_tools(
    samples: Sequence[_ToolSample],
    *,
    total_tool_ms: int,
    total_agent_ms: int,
    limit: int = 20,
) -> List[_st.ToolTimingSummary]:
    by_name: Dict[str, List[_ToolSample]] = {}
    for s in samples:
        if s.category == "approval":
            continue
        by_name.setdefault(s.name, []).append(s)
    rows: List[_st.ToolTimingSummary] = []
    for name, items in by_name.items():
        stats = compute_latency_stats([x.duration_ms for x in items])
        failed_items = [x for x in items if x.failed]
        failed_calls = len(failed_items)
        failed_ms = sum(x.duration_ms for x in failed_items)
        rows.append(
            _st.ToolTimingSummary(
                name=name,
                category=items[0].category,
                calls=len(items),
                failed_calls=failed_calls,
                failure_rate=round(failed_calls / len(items), 4) if items else 0.0,
                total_ms=stats.total_ms,
                failed_ms=failed_ms,
                avg_ms=stats.avg_ms,
                p50_ms=stats.p50_ms,
                p90_ms=stats.p90_ms,
                max_ms=stats.max_ms,
                share_of_tool_ms=(
                    round(stats.total_ms / total_tool_ms, 4) if total_tool_ms > 0 else 0.0
                ),
                share_of_agent_ms=(
                    round(stats.total_ms / total_agent_ms, 4) if total_agent_ms > 0 else 0.0
                ),
            )
        )
    rows.sort(key=lambda r: (-r.total_ms, -r.calls, r.name))
    return rows[:limit]


def _aggregate_origins(turns: Sequence[_st.TurnTimingRecord]) -> List[_st.OriginTimingSummary]:
    groups: Dict[str, List[_st.TurnTimingRecord]] = {}
    for t in turns:
        groups.setdefault(t.origin, []).append(t)
    out: List[_st.OriginTimingSummary] = []
    for orig, items in groups.items():
        ph = _sum_phases([x.phases for x in items])
        rework_rate = (
            round(ph.rework_agent_ms / ph.agent_active_ms, 4) if ph.agent_active_ms > 0 else 0.0
        )
        out.append(
            _st.OriginTimingSummary(
                origin=orig,
                is_human_origin=orig not in _AUTOMATED_ORIGINS,
                turns=len(items),
                phases=ph,
                rework_rate=rework_rate,
            )
        )
    out.sort(key=lambda o: (-o.phases.agent_active_ms, -o.turns, o.origin))
    return out


def _provider_notes_for(providers: Sequence[str]) -> List[str]:
    notes: List[str] = []
    pset = set(providers)
    if "maso" in pset or "antigravity" in pset:
        notes.append(
            "MASO/Antigravity may emit thinking in periodic blocks rather than token-by-token streams; "
            "compare llm_total_ms across providers rather than llm_wait_ms vs llm_thinking_ms alone."
        )
    if "cursor" in pset:
        notes.append(
            "Cursor ACP turns frequently omit token usage counters, so prompt-cache correlation covers metered turns only."
        )
    return notes


def _build_data_quality(
    parsed_list: Sequence[_ParsedStream], providers: Sequence[str]
) -> _st.TimingDataQuality:
    return _st.TimingDataQuality(
        metric_coverage={
            "turn_wall_ms": "exact",
            "agent_active_ms": "exact",
            "llm_total_ms": "exact",
            "llm_wait_vs_thinking_split": "partial",
            "tool_execution_ms": "exact",
            "human_approval_wait_ms": "exact",
            "context_condense_ms": "partial",
            "retry_reconnect_ms": "partial",
            "rework_agent_ms": "inferred",
            "human_typing_and_reading_ms": "unavailable",
        },
        turnless_events_skipped=sum(p.turnless_events for p in parsed_list),
        non_monotonic_timestamps_clamped=sum(p.non_monotonic_clamped for p in parsed_list),
        unclosed_turns=sum(p.unclosed_turns for p in parsed_list),
        unmatched_tool_starts=sum(p.unmatched_tool_starts for p in parsed_list),
        unmatched_tool_completions=sum(p.unmatched_tool_completions for p in parsed_list),
        unmatched_approvals=sum(p.unmatched_approvals for p in parsed_list),
        provider_notes=_provider_notes_for(providers),
        known_gaps=list(_KNOWN_OBSERVABILITY_GAPS),
    )


def _load_parsed_stream_from_sqlite(
    db: sqlite3.Connection,
    db_key: str,
    stream_id: int,
    stream_name: str,
    generation: int,
    dictionary: bytes,
    *,
    idle_threshold_seconds: int,
    goal_review_steer_ids: Optional[Set[str]] = None,
    known_max_seq: Optional[int] = None,
    fingerprint: Optional[str] = None,
    rollup_db: Optional[sqlite3.Connection] = None,
    cached_parsed_fps: Optional[Dict[Tuple[int, int, str], str]] = None,
    pending_parsed_writes: Optional[List[Tuple[int, int, str, str, bytes]]] = None,
) -> _ParsedStream:
    from .session_timing_rollup import (
        deserialize_parsed_stream,
        serialize_parsed_stream,
        steer_ids_hash,
    )

    if known_max_seq is not None:
        max_seq = known_max_seq
    else:
        max_seq_row = db.execute(
            "SELECT coalesce(max(sequence), -1) FROM stream_events WHERE name = ?",
            (stream_id,),
        ).fetchone()
        max_seq = int(max_seq_row[0]) if max_seq_row is not None else -1
    steer_frozen = frozenset(goal_review_steer_ids) if goal_review_steer_ids else frozenset()
    cache_key = (db_key, stream_name, idle_threshold_seconds, steer_frozen)
    cached = _STREAM_PARSED_CACHE.get(cache_key)
    if cached is not None and cached[0] == generation and cached[1] == max_seq:
        return cached[2]

    s_hash = steer_ids_hash(goal_review_steer_ids)
    r_key = (stream_id, idle_threshold_seconds, s_hash)
    if (
        rollup_db is not None
        and fingerprint is not None
        and cached_parsed_fps is not None
        and cached_parsed_fps.get(r_key) == fingerprint
    ):
        try:
            prow = rollup_db.execute(
                """SELECT parsed_zblob FROM stream_parsed_cache
                   WHERE stream_id = ? AND idle_threshold = ? AND steer_hash = ?""",
                r_key,
            ).fetchone()
            if prow is not None:
                restored = deserialize_parsed_stream(
                    bytes(prow[0]),
                    parsed_cls=_ParsedStream,
                    tool_sample_cls=_ToolSample,
                )
                if len(_STREAM_PARSED_CACHE) >= _STREAM_CACHE_MAX:
                    _STREAM_PARSED_CACHE.pop(next(iter(_STREAM_PARSED_CACHE)), None)
                _STREAM_PARSED_CACHE[cache_key] = (generation, max_seq, restored)
                return restored
        except Exception:
            pass

    session_id = _session_id_from_stream_name(stream_name)
    events = _extract_event_rows_optimized(db, stream_id, dictionary)
    parsed = _parse_events_into_stream(
        stream_name,
        session_id,
        events,
        idle_threshold_seconds=idle_threshold_seconds,
        goal_review_steer_ids=goal_review_steer_ids,
    )
    if len(_STREAM_PARSED_CACHE) >= _STREAM_CACHE_MAX:
        _STREAM_PARSED_CACHE.pop(next(iter(_STREAM_PARSED_CACHE)), None)
    _STREAM_PARSED_CACHE[cache_key] = (generation, max_seq, parsed)
    if rollup_db is not None and fingerprint is not None and pending_parsed_writes is not None:
        try:
            pending_parsed_writes.append(
                (
                    stream_id,
                    idle_threshold_seconds,
                    s_hash,
                    fingerprint,
                    serialize_parsed_stream(parsed),
                )
            )
        except Exception:
            pass
    return parsed


def _load_parsed_stream_from_jsonl(
    path: Path, *, idle_threshold_seconds: int
) -> Optional[_ParsedStream]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    events: List[Dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
            if isinstance(ev, dict):
                events.append(ev)
        except ValueError:
            continue
    return _parse_events_into_stream(
        str(path),
        _session_id_from_stream_name(path.name),
        events,
        idle_threshold_seconds=idle_threshold_seconds,
    )


def _resolve_session_metadata(
    session_id: str, tab_id: Optional[str], provider: str, meta: _HubMeta
) -> Tuple[
    str,
    Literal["direct_chat", "workspace_session", "subagent_chat"],
    Optional[str],
    Optional[str],
    bool,
]:
    title = session_id
    surface: Literal["direct_chat", "workspace_session", "subagent_chat"] = "direct_chat"
    workspace_id: Optional[str] = None
    workspace_name: Optional[str] = None
    archived = False

    tab = meta.tabs.get(tab_id) if tab_id else None
    sa = meta.subagents_by_tab.get(tab_id) if tab_id else None
    ms = meta.sessions_by_id.get(session_id)

    if tab is not None:
        title = str(tab.get("name") or title)
        archived = bool(tab.get("archived", False))
        if tab.get("parent_tab_id") or sa is not None:
            surface = "subagent_chat"
    if sa is not None:
        surface = "subagent_chat"
        if title == session_id and sa.get("name"):
            title = str(sa["name"])
    if ms is not None:
        surface = "workspace_session"
        workspace_id = str(ms.get("workspace_id") or "") or None
        if workspace_id:
            workspace_name = meta.workspace_names.get(workspace_id, workspace_id)
        if title == session_id and ms.get("name"):
            title = str(ms["name"])
    elif tab is not None and isinstance(tab.get("cwd"), str) and tab["cwd"].strip():
        # Match tab cwd against canonical workspace root paths (deepest match wins)
        try:
            cwd_resolved = Path(tab["cwd"]).expanduser().resolve()
        except OSError:
            cwd_resolved = None
        if cwd_resolved is not None:
            best_depth = -1
            for wid, wpath in meta.workspace_paths.items():
                try:
                    wp_resolved = Path(wpath).expanduser().resolve()
                except OSError:
                    continue
                if cwd_resolved == wp_resolved or cwd_resolved.is_relative_to(wp_resolved):
                    depth = len(wp_resolved.parts)
                    if depth > best_depth:
                        best_depth = depth
                        workspace_id = wid
                        workspace_name = meta.workspace_names.get(wid, wid)
    _ = provider
    return title, surface, workspace_id, workspace_name, archived


def _find_stream_row(
    db: sqlite3.Connection, session_or_tab_id: str
) -> Optional[Tuple[int, str, int, bytes]]:
    candidates = [
        session_or_tab_id,
        f"terminal-tab-{session_or_tab_id}",
    ]
    try:
        rows = db.execute("SELECT id, name, generation, dictionary FROM streams").fetchall()
    except sqlite3.Error:
        return None
    for sid, sname, gen, zdict in rows:
        sess = _session_id_from_stream_name(str(sname))
        if sess in candidates or str(sname) == session_or_tab_id:
            return int(sid), str(sname), int(gen), bytes(zdict)
    # Prefix match convenience for 8-char tab/session prefixes
    if len(session_or_tab_id) >= 6:
        matches = [
            (int(sid), str(sname), int(gen), bytes(zdict))
            for sid, sname, gen, zdict in rows
            if _session_id_from_stream_name(str(sname)).startswith(session_or_tab_id)
            or _session_id_from_stream_name(str(sname)).startswith(
                f"terminal-tab-{session_or_tab_id}"
            )
        ]
        if len(matches) == 1:
            return matches[0]
    return None
