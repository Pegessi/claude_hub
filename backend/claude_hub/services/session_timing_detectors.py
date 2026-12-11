"""Pure detection helpers for the session-timing forensic engine.

Extracted from :mod:`session_timing_forensics` to keep that module under the repository line
ceiling. Everything here is side-effect free: it classifies one payload, one exec script, one
inbox envelope or one provider error at a time, and the analyzer owns all aggregation.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..models.schema_domains import session_timing as _st
from .session_timing_diagnosis import format_duration_ms
from .session_timing_parser import _parse_iso_dt

_SHELL_TOOLS = frozenset({"shell", "bash", "exec", "exec_command", "run_command", "wait"})
_SEARCH_TOOLS = frozenset({"glob", "grep", "find", "search", "ripgrep", "filesearch"})
_SUBAGENT_TOOLS = frozenset({"task", "fork", "spawnagent", "queryagent", "sendinput", "agent"})

#: ``tools.*`` invocations issued from inside a MASO Code Mode ``exec`` container.
_EXEC_TOOL_CALL_RE = re.compile(r"\btools\.([A-Za-z_][A-Za-z0-9_]*)\s*\(")
#: In-script blocking wait loops, which burn wall-clock inside a single ``exec``/``wait`` call.
_EXEC_POLL_RES = (
    (
        "await new Promise",
        re.compile(
            r"new\s+Promise\s*\(\s*\(?\s*\w*\s*\)?\s*=>\s*\{?[^)]*\b(?:setTimeout|setInterval)\b"
        ),
    ),
    ("setTimeout", re.compile(r"\bsetTimeout\s*\(")),
    ("setInterval", re.compile(r"\bsetInterval\s*\(")),
    ("sleep", re.compile(r"\bsleep\b\s*\(?|\bsleep\s+\d")),
    ("while-loop", re.compile(r"\bwhile\s*\(")),
    ("tail-f", re.compile(r"\btail\s+-[fF]\b")),
    ("watch", re.compile(r"(?:^|[\s;&|])watch\s+")),
)
#: Provider-side causes that mean the system lost the work, not the human cancelling it.
_SYSTEM_INTERRUPT_RE = re.compile(
    r"runtime was no longer available"
    # Provider-side stream loss (e.g. a MASO `:11004` restart): the turn is orphaned while the
    # remote execution may still be running, so the in-flight work is lost to the Hub.
    r"|event stream disconnected"
    r"|remote execution was not stopped"
    r"|stream (?:was )?closed unexpectedly"
    r"|went silent"
    r"|failed to deliver turn"
    r"|RemoteProtocolError"
    r"|rate limit"
    r"|\b429\b"
    r"|backend runtime"
    # Antigravity ends a turn with the bare word `interrupted` when its CLI process is killed;
    # only the longer `interrupted because ...` form used to match.
    r"|\binterrupted\b"
    r"|\bdisconnected\b"
    r"|\b(?:409|410)\b"
    r"|interrupted because"
    r"|keepalive ping timed out"
    r"|resource_exhausted"
    r"|no longer available",
    re.I,
)

#: Turn-1 prompt payload above this size is treated as fixed-injection bloat.
_FIRST_TURN_CHARS_WARN = 20000
_FIRST_TURN_CHARS_HIGH = 45000
#: Fixed preamble visible without a repeated prompt: uncached provider input per LLM step. A
#: human Chat's `turn_started.summary` is only the user's message, so the repeated-prompt signal
#: is blind there; a Turn-1 step that still has to prefill this many uncached tokens is carrying a
#: fixed system/skill/tool-schema payload of that size.
_FIRST_TURN_UNCACHED_PER_STEP_WARN = 100_000
#: Conservative prefill throughput used to price uncached input as wall-clock (1 token/ms).
_PREFILL_TOKENS_PER_MS = 1
#: A turn with no ``turn_completed`` and no error is only called orphaned once this much silence
#: has passed, so a currently running turn is never booked as sunk.
_ORPHAN_GRACE = timedelta(minutes=30)
# A fence older than an hour is already a human-visible incident; past that the cost is a late
# message, not recoverable compute. Pricing the whole age turned one abandoned envelope into a
# week of "saveable" time that outranked every real bottleneck in the window.
_QUEUE_ACTIONABLE_CAP_MS = 60 * 60 * 1000
#: A single full context window, used as the unit for injection and context-pressure maths.
_CONTEXT_TOKENS_WARN = 200_000
#: A turn that re-sent this many input tokens has replayed ten full context windows. The provider
#: reports one cumulative ``usage.input`` per turn, so a per-request prompt size is not observable;
#: this prices what is measured instead of guessing a step count.
_CONTEXT_RERUN_TOKENS = 2_000_000
# Conservative cost of one LLM round-trip a single-call MASO ``exec`` forces (tool latency plus
# model turnaround). Used only to size a playbook's potential saving, never as a measured value.
MASO_EXEC_ROUND_TRIP_MS = 12_000


def _scan_exec_script(args: Any) -> Dict[str, Any]:
    """Describe one MASO ``exec``/``wait`` payload: inner tool calls, batching and blocking polls.

    ``exec`` is a batch container. Counting it as "1 tool" hides both the LLM round-trips of a
    single-call container and the serialized tool time of an unbatched multi-call container.
    """
    code = ""
    data_names: List[str] = []
    if isinstance(args, str):
        code = args
    elif isinstance(args, dict):
        code = str(args.get("code") or args.get("script") or "")
        data = args.get("data")
        if isinstance(data, list):
            for entry in data:
                if isinstance(entry, dict):
                    name = entry.get("name") or entry.get("key")
                    if isinstance(name, str) and name:
                        data_names.append(name)
        if not code and args.get("cell_id") is not None:
            return {
                "calls": 0,
                "tools": [],
                "batch": False,
                "poll": "wait-cell",
                "wait_cell": True,
                "data_entries": len(data_names),
            }
    if not code:
        return {}

    tools = _EXEC_TOOL_CALL_RE.findall(code)
    polls = [label for label, rx in _EXEC_POLL_RES if rx.search(code)]
    return {
        "calls": len(tools),
        "tools": tools[:8],
        "batch": "Promise.all" in code or "Promise.allSettled" in code,
        "poll": polls[0] if polls else "",
        "poll_all": polls[:4],
        "multi_line": "\n" in code,
        "backtick": "`" in code,
        "data_entries": len(data_names),
        "has_data_ref": "DATA." in code or "DATA[" in code,
        "snippet": code.strip().replace("\n", " ")[:180],
    }


def _host_local_tz() -> Any:
    """Timezone the Hub host writes naive wall-clock timestamps in.

    Inbox ``created_at`` was historically serialized with ``datetime.now()`` (naive host-local
    wall clock) while ``updated_at`` carries an explicit ``Z``. The host offset is therefore a
    property of the data, not of the caller's display timezone: reading it with the user-selected
    ``--tz`` shifted every naive row by the display offset (8h for UTC) and inflated a 5-minute
    stall into 226 days.
    """
    return datetime.now().astimezone().tzinfo or timezone.utc


def _parse_inbox_ts(value: Any, *, naive_tz: Any = None) -> Optional[datetime]:
    """Parse inbox timestamps, which mix naive local wall-clock and explicit UTC."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=naive_tz or _host_local_tz())
    return parsed


class _Activity:
    """Occurrence/impact accounting with an explicit "still active in the last 24h" split.

    Every observation carries its own timestamp so a playbook cannot present a 7-day total as if
    it were current. Ranking uses the 24h slice first (see ``active_sort_key``) while the window
    total stays untouched for statistical honesty.
    """

    __slots__ = (
        "count",
        "impact_ms",
        "active_24h_count",
        "active_24h_impact_ms",
        "last_seen",
        "providers",
        "active_24h_providers",
        "window_end",
        "active_since",
    )

    def __init__(self, *, window_end: datetime, active_since: datetime) -> None:
        self.count = 0
        self.impact_ms = 0
        self.active_24h_count = 0
        self.active_24h_impact_ms = 0
        self.last_seen: Optional[datetime] = None
        self.providers: Counter[str] = Counter()
        self.active_24h_providers: Counter[str] = Counter()
        self.window_end = window_end
        self.active_since = active_since

    def add(
        self, provider: str, at: Optional[datetime], impact_ms: int = 0, occurrences: int = 1
    ) -> None:
        prov = provider or "unknown"
        self.count += occurrences
        self.impact_ms += max(0, impact_ms)
        self.providers[prov] += occurrences
        if at is None:
            return
        if self.last_seen is None or at > self.last_seen:
            self.last_seen = at
        if at >= self.active_since:
            self.active_24h_count += occurrences
            self.active_24h_impact_ms += max(0, impact_ms)
            self.active_24h_providers[prov] += occurrences

    @property
    def is_active(self) -> bool:
        return self.active_24h_count > 0

    def active_sort_key(self) -> Tuple[int, int, int]:
        """Active-in-24h first, then 24h impact, then whole-window impact."""
        return (
            0 if self.is_active else 1,
            -self.active_24h_impact_ms,
            -self.impact_ms,
        )

    def apply(self, playbook: "_st.ActionablePlaybookItem") -> "_st.ActionablePlaybookItem":
        playbook.active_24h_occurrences = self.active_24h_count
        playbook.active_24h_impact_ms = self.active_24h_impact_ms
        playbook.last_seen_at = _iso(self.last_seen)
        playbook.provider_occurrences = dict(self.providers)
        playbook.provider_impact_ms = self._provider_impact()
        playbook.active_24h_by_provider = dict(self.active_24h_providers)
        return playbook

    def _provider_impact(self) -> Dict[str, int]:
        # Impact is not attributed per provider observation, so expose the occurrence split only.
        return {}


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _provider_split_text(counter: Counter[str], limit: int = 4) -> str:
    if not counter:
        return "n/a"
    return ", ".join(f"{name}: {count}" for name, count in counter.most_common(limit))


def _sort_key_for_playbook(
    playbook: "_st.ActionablePlaybookItem",
    activity_by_playbook: Dict[str, _Activity],
) -> Tuple[int, int, int, int]:
    """Rank still-active bottlenecks ahead of large-but-resolved ones.

    A 7-day window easily hides a fresh regression behind a long-fixed pattern that accumulated
    most of the window total, so the primary key is "observed in the last 24h", then recent
    impact, then whole-window impact, then estimated savings.
    """
    activity = activity_by_playbook.get(playbook.id)
    if activity is not None:
        active_rank, neg_active_impact, neg_impact = activity.active_sort_key()
        return (active_rank, neg_active_impact, neg_impact, -playbook.estimated_save_ms)
    return (1, 0, -playbook.impact_ms, -playbook.estimated_save_ms)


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
        tok in c for tok in ("merlin-cli", "mlx ", "curl ", "http://", "https://", "claude-hub ")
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
    # MASO `exec` contract and payload drift must be separated from generic JS syntax errors:
    # each one forces a full LLM round-trip to re-send the payload in a different shape.
    if provider == "maso" and tn == "exec":
        # Require the `data` entry contract itself: a bare "string value" also appears in ordinary
        # TypeErrors from an embedded script and must not be filed as payload-schema drift.
        if (
            "data entry must have" in t
            or "non-empty string key" in t
            or ("data" in t and "string value" in t)
        ):
            return (
                "maso_exec_data_schema",
                "MASO exec data 数组 schema 漂移（{key,value} 与 {name,content} 混用）",
            )
        # Python-specific evidence only: `"line "`/`"-c "` also appear in JS stack traces and
        # `bash -c`, which used to be misfiled here.
        if ("syntaxerror" in t or "indentationerror" in t) and (
            "python" in t
            or "python" in c
            or 'file "<string>"' in t
            or "traceback (most recent call last)" in t
        ):
            return (
                "maso_exec_embedded_python",
                "MASO exec 内嵌 python -c 脚本引号/SyntaxError 重试",
            )
        if "no such option" in t or "no such command" in t or "unexpected argument" in t:
            return ("cli_flag_guess", "CLI 参数/子命令猜测错误（No such option 等）")
        if (
            "syntaxerror" in t
            or "unescaped backtick" in t
            or "unexpected token" in t
            or "unexpected identifier" in t
        ):
            return ("maso_js_syntax", "MASO exec JS 语法/反引号转义报错")
    if "no such option" in t or "unexpected argument" in t:
        return ("cli_flag_guess", "CLI 参数/子命令猜测错误（No such option 等）")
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


def _collect_queue_stalls(
    db: sqlite3.Connection,
    *,
    window_start: Optional[datetime],
    window_end: datetime,
) -> Tuple[List["_st.QueueStallRecord"], int, int, int, int]:
    """Measure Chat inbox head-of-line fences from the durable inbox document.

    A ``ChatMessageEnvelope`` still sitting in ``uncertain``/``waiting`` is a *fence*: later
    messages for that Chat cannot drain past it until a human inspects the receipt or the target
    becomes available again. Three rules keep the number honest:

    * The fence is timed from its ``created_at`` to the end of the analysed window. ``updated_at``
      is a state-touch clock (a parked reason, an inspection timestamp), not the moment the fence
      lifted, so using it understated a still-stuck row to its dispatch-to-uncertain delta.
    * Naive ``created_at`` values are host-local wall clock, so they are parsed with the host
      timezone instead of the caller's display timezone.
    * ``ChatMessageEnvelope.blocks_queue`` decides head-of-line ownership. A scheduled run that
      ends up ``uncertain`` does not own the tab FIFO, so it is reported as parked (non-blocking)
      waiting rather than as queue blocking.
    """
    from .session_timing_parser import _read_doc_rows_prefix

    rows = _read_doc_rows_prefix(db, "chat_messages.json", '["messages"')
    records: List[_st.QueueStallRecord] = []
    total_ms = 0
    count = 0
    waiting_ms_total = 0
    waiting_count = 0
    for _key, payload in rows:
        if not isinstance(payload, dict):
            continue
        state = str(payload.get("state") or "")
        if state not in ("uncertain", "waiting"):
            # queued / dispatching / claimed are in-flight by design and never fence the queue.
            continue
        if payload.get("queue_released"):
            # A released fence no longer blocks the tab: later messages drain past it.
            continue
        scheduled = payload.get("scheduled_run_id") is not None
        blocks_queue = not (scheduled and state == "uncertain")
        started = _parse_inbox_ts(payload.get("created_at"))
        if started is None:
            continue
        lo: datetime = started
        hi: datetime = window_end
        if window_start is not None:
            if hi < window_start:
                continue
            if lo < window_start:
                lo = window_start
        if hi > window_end:
            hi = window_end
        stall_ms = max(0, int((hi - lo).total_seconds() * 1000))
        if stall_ms <= 0:
            continue
        reason = payload.get("waiting_reason")
        detail = str(payload.get("error") or "")
        if blocks_queue:
            count += 1
            total_ms += stall_ms
        else:
            waiting_count += 1
            waiting_ms_total += stall_ms
        records.append(
            _st.QueueStallRecord(
                tab_id=str(payload.get("tab_id") or ""),
                state=state,
                waiting_reason=str(reason) if reason else None,
                stall_ms=stall_ms,
                started_at=_iso(started),
                resolved_at=None,
                principal=str(payload.get("principal") or ""),
                detail=detail[:160],
                ongoing=True,
                blocks_queue=blocks_queue,
            )
        )
    # Blocking fences first: a 17h parked envelope and a 17h head-of-line fence tie on age, and
    # the parked one must not push the actionable row out of the capped table.
    records.sort(key=lambda r: (not r.blocks_queue, -r.stall_ms))
    return records, count, total_ms, waiting_count, waiting_ms_total


def _count_liveness_attention(
    db: sqlite3.Connection,
    *,
    window_start: Optional[datetime],
    window_end: Optional[datetime] = None,
    max_records: int = 40,
) -> Tuple[int, List[str], List[datetime], List["_st.LivenessAttentionRecord"]]:
    """Collect `liveness_attention` (`task_stalled`/`task_attention`) notifications.

    They carry no duration field, so every one is recorded with its own clock and attributed zero
    impact: the count is what matters, and the per-event records are what make an orphaned turn
    traceable to the restart that dropped it instead of leaving a bare number.
    """
    try:
        rows = db.execute(
            "SELECT created_at, task_id, kind FROM hub_events "
            "WHERE kind IN ('task_stalled','task_attention') ORDER BY created_at DESC LIMIT 500"
        ).fetchall()
    except sqlite3.Error:
        return 0, [], [], []
    count = 0
    tasks: List[str] = []
    stamps: List[datetime] = []
    records: List["_st.LivenessAttentionRecord"] = []
    for created_at, task_id, row_kind in rows:
        try:
            at = datetime.fromtimestamp(float(created_at), timezone.utc)
        except (TypeError, ValueError, OSError):
            continue
        if window_start is not None and at < window_start:
            continue
        if window_end is not None and at > window_end:
            continue
        count += 1
        stamps.append(at)
        token = str(task_id or "")
        if token and token not in tasks and len(tasks) < 20:
            tasks.append(token)
        if len(records) < max_records:
            records.append(
                _st.LivenessAttentionRecord(
                    at=at.isoformat(),
                    kind=str(row_kind or "task_stalled"),
                    task_id=token,
                    detail=(
                        "task stalled with no progress while a turn was in flight "
                        "(e.g. the provider runtime restarted under it)"
                    ),
                )
            )
    stamps.sort()
    return count, tasks, stamps, records
