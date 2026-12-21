"""O(1) pure in-memory streaming efficiency monitor for live Chat and Subagent turns.

Tracks three orthogonal dimensions with zero extra LLM calls and zero disk IO:

1. **Single-call context watermark & cache health**: tracks ``last_call_input_tokens``
   (single API request prompt size, distinct from cumulative multi-step sums),
   automatic compaction counts, step LLM latency (excluding capacity queues / retries),
   and session idle duration.
2. **Progress novelty vs pathological loops**: hashes full canonical tool arguments
   with SHA-256 (never truncated previews, preventing false collisions on shared shell
   prefixes), tracks newly reached files and successful edits/writes, and distinguishes
   healthy high-token heavy engineering tasks from stuck states (``exact_repeat``,
   ``ping_pong``, ``error_loop``, ``read_stall``, ``polling_blocked``).
3. **In-flight soft efficiency nudges**: at most once per category per turn (zero
   Turn-1 prefix cost), emitting concise nudges for long serial read-only chains
   (>=8 steps), redundant overlapping reads of an unmodified file (>=2 times), and
   consecutive bulky tool outputs (>12 KiB, >=2 times).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, Iterable, List, Literal, Mapping, Optional, Set, Tuple

from ..models.agent_stream import (
    AgentStreamEvent,
    AgentStreamEventType,
    normalize_provider_usage,
)

EfficiencyState = Literal[
    "healthy",
    "exact_repeat",
    "ping_pong",
    "error_loop",
    "read_stall",
    "polling_blocked",
]
NudgeCategory = Literal[
    "serial_readonly_chain",
    "redundant_file_read",
    "large_tool_output",
]
BannerReason = Literal[
    "idle_cache_cold",
    "compaction_drift",
    "context_heavy_slow",
]

PATHOLOGICAL_STATES = frozenset({"exact_repeat", "ping_pong", "error_loop", "polling_blocked"})

# Pathological detection defaults.
EXACT_REPEAT_THRESHOLD = 3
PING_PONG_WINDOW = 4
ERROR_LOOP_THRESHOLD = 3
READ_STALL_THRESHOLD = 12
POLL_BLOCKED_RATIO_THRESHOLD = 0.45
POLL_BLOCKED_MIN_SECONDS = 180.0

# In-flight soft nudge defaults.
SERIAL_READONLY_NUDGE_THRESHOLD = 8
REDUNDANT_READ_NUDGE_THRESHOLD = 2
LARGE_OUTPUT_BYTES_THRESHOLD = 12 * 1024
LARGE_OUTPUT_STREAK_THRESHOLD = 2
NUDGE_COOLDOWN_SECONDS = 60.0

# Main-window 32px banner trigger thresholds (user-confirmed defaults).
BANNER_HEAVY_CONTEXT_TOKENS = 140_000
BANNER_IDLE_SECONDS = 20 * 60.0
BANNER_IDLE_CONTEXT_TOKENS = 100_000
BANNER_COMPACTION_COUNT_THRESHOLD = 2
BANNER_SLOW_STEP_ABS_MS = 15_000.0
BANNER_SLOW_STEP_MIN_MS = 10_000.0
BANNER_SLOW_STEP_RATIO = 2.0

# Compaction drop detection when a provider does not emit an explicit status event.
COMPACTION_DROP_RATIO = 0.30
COMPACTION_DROP_MIN_TOKENS = 25_000
COMPACTION_DEDUPE_SECONDS = 20.0

_RECENT_CALL_WINDOW = 20
_RECENT_STEPS_BRIEF_MAX = 3
_MAX_TRACKED_FILES = 4096
_MAX_FILE_READ_RANGES = 16

_WRITE_TOOL_NAMES = frozenset(
    {
        "edit",
        "edit_file",
        "write",
        "write_file",
        "write_to_file",
        "apply_patch",
        "multi_edit",
        "multiedit",
        "notebook_edit",
        "notebookedit",
        "str_replace_editor",
        "replace_file_content",
        "multi_replace_file_content",
        "create_file",
        "patch_file",
    }
)

_READONLY_TOOL_NAMES = frozenset(
    {
        "read",
        "read_file",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "glob",
        "find_by_name",
        "list_dir",
        "ls",
        "rg",
        "grep",
        "grep_search",
        "search_code",
        "search_files",
        "codebase_search",
        "web_search",
        "search_web",
        "fetch_url",
        "read_url_content",
    }
)

_POLL_TOOL_NAMES = frozenset(
    {
        "wait",
        "wait_for",
        "sleep",
        "command_status",
        "poll",
        "poll_status",
    }
)

_SHELL_TOOL_NAMES = frozenset(
    {
        "bash",
        "shell",
        "run_command",
        "exec",
        "execute",
        "terminal",
        "run_shell_command",
        "local_shell",
        "shell_command",
    }
)

_FILE_ARG_KEYS = (
    "file_path",
    "path",
    "absolute_path",
    "AbsolutePath",
    "target_file",
    "TargetFile",
    "filename",
    "file",
    "Path",
    "SearchPath",
)

_SHELL_POLL_RE = re.compile(
    r"(?:^|[;&|(\n]\s*)(?:sleep\s+\d+|while\b[^;\n]*\bsleep\b|tail\s+-f\b)",
    re.IGNORECASE,
)
_SHELL_READONLY_PREFIX_RE = re.compile(
    r"^\s*(?:cat|head|tail|sed\s+-n|rg|grep|egrep|fgrep|find|ls|stat|wc|git\s+(?:status|diff|log|show|rev-parse|branch))\b"
)
_SHELL_MUTATION_RE = re.compile(
    r"(?:^|\s)(?:>|>>|\btee\b|\bsed\s+-i\b|\bmv\b|\bcp\b|\brm\b|\bmkdir\b|\btouch\b|\bpatch\b|\bgit\s+(?:checkout|reset|restore|apply|merge|rebase|pull|cherry-pick|stash)\b)"
)
_FILE_PATH_TOKEN_RE = re.compile(
    r"(?:/[\w./-]+\.[A-Za-z0-9_+-]+|[\w.-]+/[\w./-]+\.[A-Za-z0-9_+-]+)"
)


def canonical_args_sha256(tool_name: str, args: Any) -> str:
    """Compute a full-argument SHA-256 digest without prefix truncation.

    Hashing the full canonical representation ensures commands that share a long
    shell prefix (e.g. ``export R=...; L=...``) never collide as false repeats.
    """
    hasher = hashlib.sha256()
    hasher.update(tool_name.strip().lower().encode("utf-8", errors="replace"))
    hasher.update(b"\x00")
    try:
        serialized = json.dumps(
            args,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
    except Exception:
        serialized = repr(args)
    hasher.update(serialized.encode("utf-8", errors="replace"))
    return hasher.hexdigest()


def _normalize_tool_name(raw_name: Any) -> str:
    if not isinstance(raw_name, str):
        return "tool"
    cleaned = raw_name.strip()
    if not cleaned:
        return "tool"
    # Strip MCP/provider namespaces like `default_api:read_file` -> `read_file`.
    if ":" in cleaned:
        cleaned = cleaned.rsplit(":", 1)[-1]
    return cleaned.lower()


def _extract_command_text(args: Any) -> str:
    if isinstance(args, str):
        return args
    if isinstance(args, Mapping):
        for key in ("command", "cmd", "CommandLine", "script", "code", "input"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return ""


def _extract_file_path(tool_name: str, args: Any) -> Optional[str]:
    if isinstance(args, Mapping):
        for key in _FILE_ARG_KEYS:
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    cmd = _extract_command_text(args)
    if cmd and tool_name in _SHELL_TOOL_NAMES:
        match = _FILE_PATH_TOKEN_RE.search(cmd)
        if match:
            return match.group(0)
    return None


def _extract_line_range(args: Any) -> Tuple[int, int]:
    """Return an inclusive ``(start, end)`` line range; ``(0, 10**9)`` for whole file."""
    if not isinstance(args, Mapping):
        return (0, 10**9)
    start_val = None
    for key in ("start_line", "StartLine", "offset", "line", "from_line"):
        v = args.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            start_val = v
            break
    end_val = None
    for key in ("end_line", "EndLine", "to_line"):
        v = args.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            end_val = v
            break
    if end_val is None and start_val is not None:
        limit_val = args.get("limit") or args.get("num_lines") or args.get("lines")
        if isinstance(limit_val, int) and not isinstance(limit_val, bool) and limit_val > 0:
            end_val = start_val + limit_val - 1
    if start_val is None and end_val is None:
        return (0, 10**9)
    start = start_val if start_val is not None else 1
    end = end_val if end_val is not None else start + 200
    if end < start:
        end = start
    return (start, end)


def _ranges_overlap(a: Tuple[int, int], b: Tuple[int, int]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def _classify_tool(tool_name: str, args: Any) -> Literal["write", "readonly", "poll", "other"]:
    if tool_name in _POLL_TOOL_NAMES:
        return "poll"
    if tool_name in _WRITE_TOOL_NAMES:
        return "write"
    if tool_name in _READONLY_TOOL_NAMES:
        return "readonly"
    if tool_name in _SHELL_TOOL_NAMES:
        cmd = _extract_command_text(args).strip()
        if cmd:
            if _SHELL_POLL_RE.search(cmd):
                return "poll"
            # Treat multi-command pipes/chains with redirections or mutations as non-readonly.
            if _SHELL_MUTATION_RE.search(cmd):
                return "other"
            if _SHELL_READONLY_PREFIX_RE.match(cmd) and "&&" not in cmd and ";" not in cmd:
                return "readonly"
    return "other"


def _is_tool_failure(payload: Mapping[str, Any]) -> bool:
    raw_status = str(payload.get("status") or "").strip().lower()
    if raw_status in {"failed", "error", "declined", "rejected", "timeout"}:
        return True
    if payload.get("is_error") is True or payload.get("success") is False:
        return True
    exit_code = payload.get("exit_code")
    if exit_code is None:
        exit_code = payload.get("returncode")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        return True
    return False


def _estimate_result_bytes(payload: Mapping[str, Any]) -> int:
    explicit = payload.get("result_bytes")
    if isinstance(explicit, int) and not isinstance(explicit, bool) and explicit >= 0:
        return explicit
    for key in ("result", "output", "stdout", "content", "text"):
        val = payload.get(key)
        if isinstance(val, str):
            return len(val.encode("utf-8", errors="replace"))
        if isinstance(val, (dict, list)):
            try:
                return len(json.dumps(val, ensure_ascii=False, default=str).encode("utf-8"))
            except Exception:
                return len(repr(val))
    return 0


def _brief_step(tool_name: str, args: Any, status: Optional[str] = None) -> str:
    target = _extract_file_path(tool_name, args) or _extract_command_text(args)
    target = " ".join(target.split())
    if len(target) > 64:
        target = target[:63].rstrip() + "…"
    suffix = f" [{status}]" if status else ""
    return f"{tool_name}({target}){suffix}" if target else f"{tool_name}{suffix}"


def _extract_single_call_usage(
    record: Mapping[str, Any],
    agent_type: str,
    *,
    main_thread_id: Optional[str] = None,
) -> Tuple[Optional[int], Optional[float], bool]:
    """Extract ``(input_tokens, cache_hit_ratio, is_compaction)`` for a single LLM API call.

    Returns ``(None, None, False)`` for records that do not carry main-thread
    single-call usage, and strictly ignores subagent child threads.
    """
    agent = agent_type.lower()
    is_compaction = False
    usage: Optional[Dict[str, Any]] = None

    if agent == "maso":
        kind = record.get("type")
        data = record.get("data")
        if not isinstance(data, Mapping):
            return (None, None, False)
        root = record.get("root_agent_id")
        agent_id = data.get("agent_id", root)
        if isinstance(root, str) and isinstance(agent_id, str) and agent_id != root:
            return (None, None, False)
        if kind == "context_condensed" and not data.get("error"):
            is_compaction = True
        if "usage" in data or "input_tokens" in data or "prompt_tokens" in data:
            usage = normalize_provider_usage(dict(data), "maso")

    elif agent == "claude":
        if record.get("parent_tool_use_id"):
            return (None, None, False)
        rtype = record.get("type")
        if rtype == "assistant":
            msg = record.get("message")
            if isinstance(msg, Mapping) and isinstance(msg.get("usage"), Mapping):
                usage = normalize_provider_usage(dict(msg["usage"]), "claude")
        elif rtype == "stream_event":
            ev = record.get("event")
            if isinstance(ev, Mapping) and ev.get("type") == "message_start":
                msg = ev.get("message")
                if isinstance(msg, Mapping) and isinstance(msg.get("usage"), Mapping):
                    usage = normalize_provider_usage(dict(msg["usage"]), "claude")
        elif rtype == "system" and record.get("subtype") in {"compact_boundary", "compacted"}:
            is_compaction = True

    elif agent in {"codex", "traex"}:
        method = str(record.get("method") or "")
        raw_params = record.get("params")
        params: Mapping[str, Any] = raw_params if isinstance(raw_params, Mapping) else {}
        thread_id = params.get("threadId") or record.get("threadId")
        if (
            main_thread_id
            and isinstance(thread_id, str)
            and thread_id
            and thread_id != main_thread_id
        ):
            return (None, None, False)
        if method == "thread/tokenUsage/updated" or record.get("type") == "token_count":
            raw_payload = dict(params) if params else dict(record)
            token_usage = raw_payload.get("tokenUsage")
            info = raw_payload.get("info")
            # Only accept single-call (`last` / `last_token_usage`) counters; never
            # fall back to cumulative `total` counters which span multiple steps.
            has_single_call = (
                (isinstance(token_usage, Mapping) and isinstance(token_usage.get("last"), Mapping))
                or (isinstance(info, Mapping) and isinstance(info.get("last_token_usage"), Mapping))
                or isinstance(raw_payload.get("last_token_usage"), Mapping)
                or isinstance(raw_payload.get("lastTokenUsage"), Mapping)
            )
            if has_single_call:
                usage = normalize_provider_usage(raw_payload, "codex", prefer_cumulative=False)
        elif method in {"thread/compacted", "context/compacted"}:
            is_compaction = True

    elif agent == "antigravity":
        if record.get("event") == "step_update":
            step = record.get("step_update") or record.get("step")
            if (
                isinstance(step, Mapping)
                and not step.get("subagent_id")
                and str(step.get("step_type") or "").strip().lower() != "subagent"
            ):
                raw_usage = step.get("usage")
                if isinstance(raw_usage, Mapping):
                    inp = raw_usage.get("input_tokens")
                    cached = raw_usage.get("cache_read_tokens", 0)
                    if (
                        isinstance(inp, int)
                        and not isinstance(inp, bool)
                        and isinstance(cached, int)
                        and not isinstance(cached, bool)
                        and inp >= 0
                        and cached >= 0
                    ):
                        total_in = inp + cached
                        ratio = (cached / total_in) if total_in > 0 else 0.0
                        return (total_in, ratio, False)

    elif agent == "cursor":
        if record.get("type") in {"assistant", "message"}:
            raw_u = record.get("usage")
            if isinstance(raw_u, Mapping):
                usage = normalize_provider_usage(dict(raw_u), "cursor")

    if usage is None:
        return (None, None, is_compaction)
    inp_val = usage.get("input")
    if not isinstance(inp_val, int) or isinstance(inp_val, bool) or inp_val <= 0:
        return (None, None, is_compaction)
    cached_val = usage.get("cached", 0)
    cached_int = (
        cached_val if isinstance(cached_val, int) and not isinstance(cached_val, bool) else 0
    )
    cache_ratio = min(1.0, max(0.0, cached_int / inp_val)) if inp_val > 0 else 0.0
    return (inp_val, cache_ratio, is_compaction)


@dataclass(frozen=True)
class EfficiencyNudge:
    """One in-flight efficiency coaching hint emitted at most once per category per turn."""

    category: NudgeCategory
    message: str


@dataclass(frozen=True)
class MainChatBannerState:
    """UI presentation contract for the 32px main-chat efficiency strip."""

    should_show: bool = False
    reason: Optional[BannerReason] = None
    reasons: Tuple[BannerReason, ...] = ()
    severity: Literal["none", "warning", "high"] = "none"
    headline: str = ""
    detail: str = ""
    cta_label: str = "一键带摘要开新窗"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "should_show": self.should_show,
            "reason": self.reason,
            "reasons": list(self.reasons),
            "severity": self.severity,
            "headline": self.headline,
            "detail": self.detail,
            "cta_label": self.cta_label,
        }


@dataclass(frozen=True)
class EfficiencySnapshot:
    """Immutable O(1) snapshot of a session's live efficiency state."""

    efficiency_state: EfficiencyState = "healthy"
    advisory_reason: Optional[str] = None
    last_call_input_tokens: Optional[int] = None
    first_call_input_tokens: Optional[int] = None
    peak_call_input_tokens: Optional[int] = None
    last_call_cache_hit_ratio: Optional[float] = None
    compaction_count: int = 0
    novel_progress_count: int = 0
    tool_calls_total: int = 0
    unique_call_ratio: float = 1.0
    err_streak: int = 0
    read_stall_streak: int = 0
    poll_blocked_seconds: float = 0.0
    poll_time_ratio: float = 0.0
    avg_recent_step_llm_ms: Optional[float] = None
    baseline_step_llm_ms: Optional[float] = None
    idle_seconds: float = 0.0
    turn_in_flight: bool = False
    recent_steps_brief: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "efficiency_state": self.efficiency_state,
            "advisory_reason": self.advisory_reason,
            "last_call_input_tokens": self.last_call_input_tokens,
            "first_call_input_tokens": self.first_call_input_tokens,
            "peak_call_input_tokens": self.peak_call_input_tokens,
            "last_call_cache_hit_ratio": self.last_call_cache_hit_ratio,
            "compaction_count": self.compaction_count,
            "novel_progress_count": self.novel_progress_count,
            "tool_calls_total": self.tool_calls_total,
            "unique_call_ratio": round(self.unique_call_ratio, 3),
            "err_streak": self.err_streak,
            "read_stall_streak": self.read_stall_streak,
            "poll_blocked_seconds": round(self.poll_blocked_seconds, 1),
            "poll_time_ratio": round(self.poll_time_ratio, 3),
            "avg_recent_step_llm_ms": (
                round(self.avg_recent_step_llm_ms, 1)
                if self.avg_recent_step_llm_ms is not None
                else None
            ),
            "baseline_step_llm_ms": (
                round(self.baseline_step_llm_ms, 1)
                if self.baseline_step_llm_ms is not None
                else None
            ),
            "idle_seconds": round(self.idle_seconds, 1),
            "turn_in_flight": self.turn_in_flight,
            "recent_steps_brief": list(self.recent_steps_brief),
        }


@dataclass
class _OpenToolCall:
    call_id: str
    tool_name: str
    kind: Literal["write", "readonly", "poll", "other"]
    args_hash: str
    file_path: Optional[str]
    started_at: float
    step_id: int
    brief: str


@dataclass
class LiveEfficiencyTracker:
    """Pure in-memory O(1) streaming efficiency monitor attached to one session."""

    session_id: str = ""
    tab_id: Optional[str] = None
    agent_type: str = ""
    exact_repeat_threshold: int = EXACT_REPEAT_THRESHOLD
    error_loop_threshold: int = ERROR_LOOP_THRESHOLD
    read_stall_threshold: int = READ_STALL_THRESHOLD
    poll_blocked_ratio_threshold: float = POLL_BLOCKED_RATIO_THRESHOLD
    poll_blocked_min_seconds: float = POLL_BLOCKED_MIN_SECONDS
    serial_readonly_nudge_threshold: int = SERIAL_READONLY_NUDGE_THRESHOLD
    redundant_read_nudge_threshold: int = REDUNDANT_READ_NUDGE_THRESHOLD
    large_output_bytes_threshold: int = LARGE_OUTPUT_BYTES_THRESHOLD
    large_output_streak_threshold: int = LARGE_OUTPUT_STREAK_THRESHOLD
    nudge_cooldown_seconds: float = NUDGE_COOLDOWN_SECONDS

    # Cross-turn session metrics.
    last_call_input_tokens: Optional[int] = None
    first_call_input_tokens: Optional[int] = None
    peak_call_input_tokens: Optional[int] = None
    last_call_cache_hit_ratio: Optional[float] = None
    compaction_count: int = 0
    _last_compaction_mono: Optional[float] = None
    _pending_explicit_compaction_drop: bool = False
    last_activity_at: float = field(default_factory=time.monotonic)
    last_activity_wall_at: float = field(default_factory=time.time)
    last_turn_completed_wall_at: Optional[float] = None
    baseline_step_llm_ms: Optional[float] = None
    _recent_step_llm_ms: Deque[float] = field(default_factory=lambda: deque(maxlen=6))
    _baseline_samples: List[float] = field(default_factory=list)
    _seen_files_session: Set[str] = field(default_factory=set)

    # Active-turn state.
    turn_in_flight: bool = False
    _turn_started_at: Optional[float] = None
    _llm_wait_started_at: Optional[float] = None
    _step_counter: int = 0
    _current_step_tool_count: int = 0
    _current_step_all_readonly: bool = True
    _serial_readonly_step_streak: int = 0
    _large_output_streak: int = 0

    _open_calls: Dict[str, _OpenToolCall] = field(default_factory=dict)
    _recent_hashes: Deque[str] = field(default_factory=lambda: deque(maxlen=_RECENT_CALL_WINDOW))
    _recent_kinds: Deque[str] = field(default_factory=lambda: deque(maxlen=_RECENT_CALL_WINDOW))
    _recent_steps_brief: Deque[str] = field(
        default_factory=lambda: deque(maxlen=_RECENT_STEPS_BRIEF_MAX)
    )
    _consecutive_same_hash: int = 0
    _last_call_hash: Optional[str] = None
    _err_streak: int = 0
    _read_stall_streak: int = 0
    _novel_progress_count: int = 0
    _tool_calls_total: int = 0
    _poll_blocked_seconds: float = 0.0
    _poll_progress_baseline: int = 0
    _file_read_ranges: Dict[str, List[Tuple[int, int]]] = field(default_factory=dict)
    _emitted_nudges: Set[NudgeCategory] = field(default_factory=set)
    _last_nudge_at: Optional[float] = None

    _state: EfficiencyState = "healthy"
    _advisory_reason: Optional[str] = None

    # ── lifecycle hooks ──────────────────────────────────────────────────

    def on_turn_started(
        self, *, now_mono: Optional[float] = None, now_wall: Optional[float] = None
    ) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        self.turn_in_flight = True
        self._turn_started_at = now
        self._llm_wait_started_at = now
        self.last_activity_at = now
        self.last_activity_wall_at = wall
        self.first_call_input_tokens = None
        self.peak_call_input_tokens = None
        self._reset_turn_windows()

    def on_turn_completed(
        self, *, now_mono: Optional[float] = None, now_wall: Optional[float] = None
    ) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        self._finalize_current_step(now)
        self.turn_in_flight = False
        self._llm_wait_started_at = None
        self._open_calls.clear()
        self.last_activity_at = now
        self.last_activity_wall_at = wall
        self.last_turn_completed_wall_at = wall

    def mark_resumed(self, *, now_mono: Optional[float] = None) -> None:
        """Reset pathological sliding windows after human or parent intervention.

        Preserves cross-turn context metrics (``last_call_input_tokens``,
        ``compaction_count``) while clearing loop counters so a freshly steered
        or extended agent is not immediately re-flagged.
        """
        now = time.monotonic() if now_mono is None else now_mono
        self._recent_hashes.clear()
        self._recent_kinds.clear()
        self._consecutive_same_hash = 0
        self._last_call_hash = None
        self._err_streak = 0
        self._read_stall_streak = 0
        self._poll_blocked_seconds = 0.0
        self._poll_progress_baseline = self._novel_progress_count
        self._serial_readonly_step_streak = 0
        self._large_output_streak = 0
        self._state = "healthy"
        self._advisory_reason = None
        self.last_activity_at = now
        self._turn_started_at = now if self.turn_in_flight else self._turn_started_at

    def _reset_turn_windows(self) -> None:
        self._step_counter = 0
        self._current_step_tool_count = 0
        self._current_step_all_readonly = True
        self._serial_readonly_step_streak = 0
        self._large_output_streak = 0
        self._open_calls.clear()
        self._recent_hashes.clear()
        self._recent_kinds.clear()
        self._recent_steps_brief.clear()
        self._consecutive_same_hash = 0
        self._last_call_hash = None
        self._err_streak = 0
        self._read_stall_streak = 0
        self._novel_progress_count = 0
        self._tool_calls_total = 0
        self._poll_blocked_seconds = 0.0
        self._poll_progress_baseline = 0
        self._file_read_ranges.clear()
        self._emitted_nudges.clear()
        self._last_nudge_at = None
        self._state = "healthy"
        self._advisory_reason = None

    # ── usage & compaction observation ───────────────────────────────────

    def observe_raw_record(
        self,
        record: Mapping[str, Any],
        *,
        agent_type: Optional[str] = None,
        main_thread_id: Optional[str] = None,
        now_mono: Optional[float] = None,
        now_wall: Optional[float] = None,
    ) -> None:
        """Observe a raw provider record for single-call usage and compaction."""
        now = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        effective_agent = agent_type or self.agent_type
        if not effective_agent:
            return
        input_tokens, cache_ratio, is_compaction = _extract_single_call_usage(
            record, effective_agent, main_thread_id=main_thread_id
        )
        if is_compaction:
            self.record_compaction(now_mono=now, explicit=True)
        if input_tokens is not None:
            self.record_single_call_usage(
                input_tokens,
                cache_hit_ratio=cache_ratio,
                now_mono=now,
                now_wall=wall,
            )

    def record_compaction(
        self, *, now_mono: Optional[float] = None, explicit: bool = False
    ) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        if (
            self._last_compaction_mono is not None
            and (now - self._last_compaction_mono) < COMPACTION_DEDUPE_SECONDS
        ):
            if explicit:
                self._pending_explicit_compaction_drop = True
            return
        self.compaction_count += 1
        self._last_compaction_mono = now
        if explicit:
            self._pending_explicit_compaction_drop = True

    def record_single_call_usage(
        self,
        input_tokens: int,
        *,
        cache_hit_ratio: Optional[float] = None,
        now_mono: Optional[float] = None,
        now_wall: Optional[float] = None,
    ) -> None:
        """Record one API call's prompt size (never a multi-step cumulative sum)."""
        if input_tokens <= 0:
            return
        now = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        prev = self.last_call_input_tokens
        if (
            prev is not None
            and prev >= COMPACTION_DROP_MIN_TOKENS
            and (prev - input_tokens) >= COMPACTION_DROP_MIN_TOKENS
            and (prev - input_tokens) / prev >= COMPACTION_DROP_RATIO
        ):
            if self._pending_explicit_compaction_drop:
                # Consume the explicit compaction latch without double-counting even
                # when the post-compaction cache-cold LLM call took >20 seconds.
                self._pending_explicit_compaction_drop = False
            else:
                self.record_compaction(now_mono=now, explicit=False)
        elif prev is not None and input_tokens > prev:
            self._pending_explicit_compaction_drop = False
        if self.first_call_input_tokens is None:
            self.first_call_input_tokens = input_tokens
        self.last_call_input_tokens = input_tokens
        if self.peak_call_input_tokens is None or input_tokens > self.peak_call_input_tokens:
            self.peak_call_input_tokens = input_tokens
        if cache_hit_ratio is not None:
            self.last_call_cache_hit_ratio = min(1.0, max(0.0, float(cache_hit_ratio)))
        self.last_activity_at = now
        self.last_activity_wall_at = wall

    def _record_step_llm_latency(self, now: float, *, waiting_for_capacity: bool) -> None:
        if waiting_for_capacity:
            self._llm_wait_started_at = None
            return
        if self._llm_wait_started_at is None:
            return
        elapsed_ms = max(0.0, (now - self._llm_wait_started_at) * 1000.0)
        self._llm_wait_started_at = None
        if elapsed_ms <= 0.0:
            return
        self._recent_step_llm_ms.append(elapsed_ms)
        if len(self._baseline_samples) < 4:
            self._baseline_samples.append(elapsed_ms)
            self.baseline_step_llm_ms = sum(self._baseline_samples) / len(self._baseline_samples)

    # ── normalized event observation ─────────────────────────────────────

    def _finalize_current_step(self, now: float) -> Optional[EfficiencyNudge]:
        if self._current_step_tool_count == 0:
            return None
        if self._current_step_tool_count == 1 and self._current_step_all_readonly:
            self._serial_readonly_step_streak += 1
        else:
            self._serial_readonly_step_streak = 0
        self._current_step_tool_count = 0
        self._current_step_all_readonly = True
        if self._serial_readonly_step_streak >= self.serial_readonly_nudge_threshold:
            return self._try_emit_nudge(
                "serial_readonly_chain",
                (
                    f"[Efficiency hint] You have run {self._serial_readonly_step_streak} "
                    "consecutive single-tool read-only steps. Batch independent file reads "
                    "or searches in parallel in one step to save round-trip latency and tokens."
                ),
                now_mono=now,
            )
        return None

    def _try_emit_nudge(
        self,
        category: NudgeCategory,
        message: str,
        *,
        now_mono: Optional[float] = None,
    ) -> Optional[EfficiencyNudge]:
        if category in self._emitted_nudges:
            return None
        now = time.monotonic() if now_mono is None else now_mono
        if (
            self._last_nudge_at is not None
            and (now - self._last_nudge_at) < self.nudge_cooldown_seconds
        ):
            return None
        self._emitted_nudges.add(category)
        self._last_nudge_at = now
        return EfficiencyNudge(category=category, message=message)

    def _note_novel_progress(
        self,
        now: float,
        *,
        wrote_file: Optional[str] = None,
        is_write: bool = False,
    ) -> None:
        self._novel_progress_count += 1
        self._read_stall_streak = 0
        if is_write or wrote_file:
            if wrote_file:
                self._file_read_ranges.pop(wrote_file, None)
            else:
                # Patch tools like apply_patch may edit files without exposing a single
                # file_path argument; clear cached read ranges to prevent false nudges.
                self._file_read_ranges.clear()
            self._err_streak = 0
            self._recent_hashes.clear()
            self._recent_kinds.clear()
            self._consecutive_same_hash = 0
            self._last_call_hash = None
            self._poll_blocked_seconds = 0.0
            self._poll_progress_baseline = self._novel_progress_count
            self._state = "healthy"
            self._advisory_reason = None
        elif self._state == "read_stall":
            self._state = "healthy"
            self._advisory_reason = None
        self.last_activity_at = now

    def _evaluate_pathological_state(self, now: float) -> None:
        # Priority order: exact_repeat > ping_pong > error_loop > polling_blocked > read_stall.
        if self._consecutive_same_hash >= self.exact_repeat_threshold:
            self._state = "exact_repeat"
            last_step = self._recent_steps_brief[-1] if self._recent_steps_brief else "same call"
            self._advisory_reason = (
                f"exact_repeat: identical tool call repeated {self._consecutive_same_hash}x "
                f"({last_step})"
            )
            return

        if len(self._recent_hashes) >= PING_PONG_WINDOW:
            h1 = self._recent_hashes[-4]
            h2 = self._recent_hashes[-3]
            h3 = self._recent_hashes[-2]
            h4 = self._recent_hashes[-1]
            k_tail = list(self._recent_kinds)[-PING_PONG_WINDOW:]
            if h1 == h3 and h2 == h4 and h1 != h2 and "write" not in k_tail:
                self._state = "ping_pong"
                self._advisory_reason = (
                    "ping_pong: alternating A->B->A->B tool calls with no file write"
                )
                return

        if self._err_streak >= self.error_loop_threshold:
            self._state = "error_loop"
            self._advisory_reason = (
                f"error_loop: {self._err_streak} consecutive tool errors without recovery"
            )
            return

        poll_total = self._live_poll_seconds(now)
        elapsed = (
            max(1.0, now - self._turn_started_at)
            if self._turn_started_at is not None
            else max(1.0, poll_total)
        )
        poll_ratio = poll_total / elapsed
        if (
            poll_total >= self.poll_blocked_min_seconds
            and poll_ratio >= self.poll_blocked_ratio_threshold
            and self._novel_progress_count <= self._poll_progress_baseline
        ):
            self._state = "polling_blocked"
            self._advisory_reason = (
                f"polling_blocked: {int(poll_total)}s ({int(poll_ratio * 100)}%) spent in "
                "wait/sleep with no new progress"
            )
            return

        if self._read_stall_streak >= self.read_stall_threshold:
            self._state = "read_stall"
            self._advisory_reason = (
                f"read_stall: {self._read_stall_streak} consecutive read-only steps "
                "with 0 new files"
            )
            return

        self._state = "healthy"
        self._advisory_reason = None

    def _live_poll_seconds(self, now: float) -> float:
        inflight_poll = sum(
            max(0.0, now - call.started_at)
            for call in self._open_calls.values()
            if call.kind == "poll"
        )
        return self._poll_blocked_seconds + inflight_poll

    def observe_event(
        self,
        event: AgentStreamEvent,
        *,
        waiting_for_capacity: bool = False,
        now_mono: Optional[float] = None,
        now_wall: Optional[float] = None,
    ) -> Optional[EfficiencyNudge]:
        """Observe one normalized ``AgentStreamEvent`` in O(1) time.

        Returns an optional ``EfficiencyNudge`` when an in-flight anti-pattern
        threshold crosses for the first time in this turn.
        """
        payload = event.payload if isinstance(event.payload, Mapping) else {}
        if payload.get("subagent_thread"):
            # Never attribute nested sub-thread activity to the main session's loop detector.
            return None

        now = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall

        if event.type == AgentStreamEventType.TURN_STARTED:
            self.on_turn_started(now_mono=now, now_wall=wall)
            return None

        if event.type == AgentStreamEventType.STATUS:
            provider_status = str(payload.get("provider_status") or "").strip().lower()
            if provider_status == "context_condensed":
                status_text = str(payload.get("text") or "").strip().lower()
                if not payload.get("error") and "failed" not in status_text:
                    self.record_compaction(now_mono=now, explicit=True)
            elif provider_status in {"queued", "retrying", "queue/status", "provider/reconnecting"}:
                self._llm_wait_started_at = None
            return None

        if event.type == AgentStreamEventType.TEXT_DELTA:
            self._record_step_llm_latency(now, waiting_for_capacity=waiting_for_capacity)
            self.last_activity_at = now
            self.last_activity_wall_at = wall
            return None

        if event.type == AgentStreamEventType.TOOL_CALL_STARTED:
            if not self.turn_in_flight:
                self.on_turn_started(now_mono=now, now_wall=wall)
            nudge: Optional[EfficiencyNudge] = None
            if not self._open_calls:
                self._record_step_llm_latency(now, waiting_for_capacity=waiting_for_capacity)
                prev_nudge = self._finalize_current_step(now)
                if prev_nudge is not None:
                    nudge = prev_nudge
                self._step_counter += 1

            raw_name = payload.get("name") or payload.get("tool") or "tool"
            tool_name = _normalize_tool_name(raw_name)
            args = payload.get("args")
            if args is None:
                args = payload.get("input")
            call_id = str(
                event.call_id or payload.get("tool_call_id") or f"call-{self._tool_calls_total + 1}"
            )
            args_hash = canonical_args_sha256(tool_name, args)
            kind = _classify_tool(tool_name, args)
            file_path = _extract_file_path(tool_name, args)
            brief = _brief_step(tool_name, args)

            self._tool_calls_total += 1
            self._current_step_tool_count += 1
            if kind != "readonly":
                self._current_step_all_readonly = False

            self._open_calls[call_id] = _OpenToolCall(
                call_id=call_id,
                tool_name=tool_name,
                kind=kind,
                args_hash=args_hash,
                file_path=file_path,
                started_at=now,
                step_id=self._step_counter,
                brief=brief,
            )

            # Consecutive identical full-arg call tracking.
            if args_hash == self._last_call_hash:
                self._consecutive_same_hash += 1
            else:
                self._last_call_hash = args_hash
                self._consecutive_same_hash = 1
            self._recent_hashes.append(args_hash)
            self._recent_kinds.append(kind)
            self._recent_steps_brief.append(brief)

            # File novelty & redundant overlapping read detection.
            is_new_file = False
            if file_path and file_path not in self._seen_files_session:
                if len(self._seen_files_session) < _MAX_TRACKED_FILES:
                    self._seen_files_session.add(file_path)
                is_new_file = True

            if kind == "readonly":
                if is_new_file:
                    self._note_novel_progress(now)
                else:
                    self._read_stall_streak += 1
                if file_path and tool_name in {"read", "read_file", "view_file"}:
                    line_range = _extract_line_range(args)
                    prior_ranges = self._file_read_ranges.setdefault(file_path, [])
                    overlaps = sum(1 for prev in prior_ranges if _ranges_overlap(prev, line_range))
                    if len(prior_ranges) < _MAX_FILE_READ_RANGES:
                        prior_ranges.append(line_range)
                    if overlaps + 1 >= self.redundant_read_nudge_threshold and nudge is None:
                        nudge = self._try_emit_nudge(
                            "redundant_file_read",
                            (
                                f"[Efficiency hint] You already read overlapping lines of "
                                f"`{file_path}` in this turn without modifying it. Reuse the "
                                "content already in context instead of re-reading."
                            ),
                            now_mono=now,
                        )
            elif kind == "other":
                cmd = _extract_command_text(args)
                if cmd and _SHELL_MUTATION_RE.search(cmd):
                    # Shell mutation may modify files on disk; clear cached read ranges.
                    if file_path:
                        self._file_read_ranges.pop(file_path, None)
                    else:
                        self._file_read_ranges.clear()
                if is_new_file:
                    self._note_novel_progress(now)
            elif kind == "poll":
                if self._poll_blocked_seconds == 0.0:
                    self._poll_progress_baseline = self._novel_progress_count

            self.last_activity_at = now
            self.last_activity_wall_at = wall
            self._evaluate_pathological_state(now)
            return nudge

        if event.type == AgentStreamEventType.TOOL_CALL_COMPLETED:
            call_id = str(event.call_id or payload.get("tool_call_id") or "")
            open_call = self._open_calls.pop(call_id, None)
            failed = _is_tool_failure(payload)
            nudge = None

            if open_call is not None:
                if open_call.kind == "poll":
                    self._poll_blocked_seconds += max(0.0, now - open_call.started_at)
                if failed:
                    self._err_streak += 1
                    self._recent_steps_brief.append(f"{open_call.brief} [failed]")
                else:
                    self._err_streak = 0
                    if open_call.kind == "write":
                        self._note_novel_progress(
                            now, wrote_file=open_call.file_path, is_write=True
                        )
            else:
                if failed:
                    self._err_streak += 1
                else:
                    self._err_streak = 0

            result_bytes = _estimate_result_bytes(payload)
            if result_bytes > self.large_output_bytes_threshold:
                self._large_output_streak += 1
                if self._large_output_streak >= self.large_output_streak_threshold:
                    nudge = self._try_emit_nudge(
                        "large_tool_output",
                        (
                            f"[Efficiency hint] {self._large_output_streak} consecutive tool "
                            f"outputs exceeded {self.large_output_bytes_threshold // 1024}KB. "
                            "Redirect verbose command output to a temp file and inspect only "
                            "relevant slices with `rg` or `tail`."
                        ),
                        now_mono=now,
                    )
            else:
                self._large_output_streak = 0

            if not self._open_calls:
                self._llm_wait_started_at = now
                step_nudge = self._finalize_current_step(now)
                if nudge is None and step_nudge is not None:
                    nudge = step_nudge

            self.last_activity_at = now
            self.last_activity_wall_at = wall
            self._evaluate_pathological_state(now)
            return nudge

        if event.type == AgentStreamEventType.TURN_COMPLETED:
            usage = payload.get("usage")
            if isinstance(usage, Mapping):
                # Prefer explicit single-call watermark if present; only fall back to
                # turn usage input when no single-call usage was recorded yet and the
                # turn had <=1 tool call (so multi-step cumulative sums never inflate it).
                explicit_last = usage.get("last_call_input_tokens")
                if (
                    isinstance(explicit_last, int)
                    and not isinstance(explicit_last, bool)
                    and explicit_last > 0
                ):
                    self.record_single_call_usage(explicit_last, now_mono=now, now_wall=wall)
                elif self.last_call_input_tokens is None and self._tool_calls_total <= 1:
                    inp = usage.get("input") or usage.get("input_tokens")
                    if isinstance(inp, int) and not isinstance(inp, bool) and inp > 0:
                        self.record_single_call_usage(inp, now_mono=now, now_wall=wall)
            self.on_turn_completed(now_mono=now, now_wall=wall)
            return None

        return None

    # ── read-only projections ────────────────────────────────────────────

    def snapshot(
        self,
        *,
        now_mono: Optional[float] = None,
        now_wall: Optional[float] = None,
    ) -> EfficiencySnapshot:
        now = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        if self.turn_in_flight:
            self._evaluate_pathological_state(now)
        poll_total = (
            self._live_poll_seconds(now) if self.turn_in_flight else self._poll_blocked_seconds
        )
        elapsed = (
            max(1.0, now - self._turn_started_at)
            if self.turn_in_flight and self._turn_started_at is not None
            else max(1.0, poll_total)
        )
        poll_ratio = min(1.0, poll_total / elapsed) if poll_total > 0 else 0.0
        unique_ratio = (
            len(set(self._recent_hashes)) / len(self._recent_hashes) if self._recent_hashes else 1.0
        )
        avg_ms = (
            sum(self._recent_step_llm_ms) / len(self._recent_step_llm_ms)
            if self._recent_step_llm_ms
            else None
        )
        idle_ref = (
            self.last_turn_completed_wall_at
            if self.last_turn_completed_wall_at is not None
            else self.last_activity_wall_at
        )
        idle_s = 0.0 if self.turn_in_flight else max(0.0, wall - idle_ref)
        return EfficiencySnapshot(
            efficiency_state=self._state,
            advisory_reason=self._advisory_reason,
            last_call_input_tokens=self.last_call_input_tokens,
            first_call_input_tokens=self.first_call_input_tokens,
            peak_call_input_tokens=self.peak_call_input_tokens,
            last_call_cache_hit_ratio=self.last_call_cache_hit_ratio,
            compaction_count=self.compaction_count,
            novel_progress_count=self._novel_progress_count,
            tool_calls_total=self._tool_calls_total,
            unique_call_ratio=unique_ratio,
            err_streak=self._err_streak,
            read_stall_streak=self._read_stall_streak,
            poll_blocked_seconds=poll_total,
            poll_time_ratio=poll_ratio,
            avg_recent_step_llm_ms=avg_ms,
            baseline_step_llm_ms=self.baseline_step_llm_ms,
            idle_seconds=idle_s,
            turn_in_flight=self.turn_in_flight,
            recent_steps_brief=tuple(self._recent_steps_brief),
        )


def evaluate_main_chat_banner(snap: EfficiencySnapshot) -> MainChatBannerState:
    """Evaluate the 3 user-confirmed main-window banner trigger conditions.

    Returns ``should_show=False`` during normal healthy sessions so the UI
    stays completely uncluttered.
    """
    reasons: List[BannerReason] = []
    tokens = snap.last_call_input_tokens or 0
    tokens_k = max(1, round(tokens / 1000))

    # Condition 2: Idle >= 20 min (cache likely expired) AND context >= 100K.
    if (
        not snap.turn_in_flight
        and snap.idle_seconds >= BANNER_IDLE_SECONDS
        and tokens >= BANNER_IDLE_CONTEXT_TOKENS
    ):
        reasons.append("idle_cache_cold")

    # Condition 3: Automatic compaction count >= 2.
    if snap.compaction_count >= BANNER_COMPACTION_COUNT_THRESHOLD:
        reasons.append("compaction_drift")

    # Condition 1: Single-call context >= 140K AND step response clearly slower.
    step_slow = False
    if snap.avg_recent_step_llm_ms is not None:
        if snap.avg_recent_step_llm_ms >= BANNER_SLOW_STEP_ABS_MS:
            step_slow = True
        elif (
            snap.baseline_step_llm_ms is not None
            and snap.baseline_step_llm_ms > 0
            and snap.avg_recent_step_llm_ms >= BANNER_SLOW_STEP_MIN_MS
            and snap.avg_recent_step_llm_ms >= snap.baseline_step_llm_ms * BANNER_SLOW_STEP_RATIO
        ):
            step_slow = True
    if tokens >= BANNER_HEAVY_CONTEXT_TOKENS and step_slow:
        reasons.append("context_heavy_slow")

    if not reasons:
        return MainChatBannerState(should_show=False)

    primary = reasons[0]
    severity: Literal["none", "warning", "high"] = (
        "high"
        if (primary == "idle_cache_cold" or snap.compaction_count >= 3 or tokens >= 180_000)
        else "warning"
    )

    if primary == "idle_cache_cold":
        idle_mins = max(20, int(snap.idle_seconds // 60))
        headline = f"会话已空闲 {idle_mins} 分钟，继续发送将全价重算约 {tokens_k}K 上下文"
        detail = "缓存大概率已过期，建议带着摘要开一个干净的新窗口继续"
        cta = "一键带摘要开新窗"
    elif primary == "compaction_drift":
        headline = f"本会话已自动压缩 {snap.compaction_count} 次，早期细节可能衰减"
        detail = (
            f"当前单次上下文约 {tokens_k}K，建议带核心结论开新窗口以保持精准度"
            if tokens > 0
            else "建议带核心结论开新窗口以保持精准度"
        )
        cta = "一键带摘要开新窗"
    else:
        avg_sec = max(1, round((snap.avg_recent_step_llm_ms or 0.0) / 1000.0))
        headline = f"单次上下文已达 {tokens_k}K，近期单步平均等待 {avg_sec}s"
        detail = "上下文偏重导致响应变慢，可一键提取摘要在新窗口无缝接力"
        cta = "一键带摘要开新窗"

    return MainChatBannerState(
        should_show=True,
        reason=primary,
        reasons=tuple(reasons),
        severity=severity,
        headline=headline,
        detail=detail,
        cta_label=cta,
    )


def hydrate_snapshot_from_events(
    events: Iterable[AgentStreamEvent],
    *,
    now_wall: Optional[float] = None,
) -> EfficiencySnapshot:
    """Reconstruct a lightweight session efficiency snapshot from persisted events.

    Used when a tab's live tailer has been idle-reaped (e.g. after >=20m idle)
    so ``GET /api/tabs/{tab_id}/efficiency`` still accurately detects cold-cache
    and compaction conditions without cold-starting the provider runtime.
    """
    wall = time.time() if now_wall is None else now_wall
    compactions = 0
    last_tokens: Optional[int] = None
    last_cache_ratio: Optional[float] = None
    last_completed_wall: Optional[float] = None
    turn_started_ts: Optional[float] = None
    recent_step_ms: Deque[float] = deque(maxlen=6)
    baseline_samples: List[float] = []
    turn_in_flight = False
    open_tools = 0
    turn_llm_steps = 1
    last_tool_done_ts: Optional[float] = None
    saw_explicit_compaction_since_usage = False

    for event in events:
        payload = event.payload if isinstance(event.payload, Mapping) else {}
        if payload.get("subagent_thread"):
            continue
        ts = event.created_at.timestamp() if event.created_at is not None else wall
        if event.type == AgentStreamEventType.TURN_STARTED:
            turn_in_flight = True
            turn_started_ts = ts
            last_tool_done_ts = ts
            open_tools = 0
            turn_llm_steps = 1
        elif event.type == AgentStreamEventType.STATUS:
            if str(payload.get("provider_status") or "").strip().lower() == "context_condensed":
                status_text = str(payload.get("text") or "").strip().lower()
                if not payload.get("error") and "failed" not in status_text:
                    compactions += 1
                    saw_explicit_compaction_since_usage = True
        elif event.type == AgentStreamEventType.TOOL_CALL_STARTED:
            if open_tools == 0:
                turn_llm_steps += 1
                if last_tool_done_ts is not None:
                    delta_ms = max(0.0, (ts - last_tool_done_ts) * 1000.0)
                    if 0.0 < delta_ms < 600_000.0:
                        recent_step_ms.append(delta_ms)
                        if len(baseline_samples) < 4:
                            baseline_samples.append(delta_ms)
            open_tools += 1
        elif event.type == AgentStreamEventType.TOOL_CALL_COMPLETED:
            open_tools = max(0, open_tools - 1)
            if open_tools == 0:
                last_tool_done_ts = ts
        elif event.type == AgentStreamEventType.TURN_COMPLETED:
            turn_in_flight = False
            last_completed_wall = ts
            open_tools = 0
            if turn_started_ts is not None and not recent_step_ms:
                delta_ms = max(0.0, (ts - turn_started_ts) * 1000.0)
                if 0.0 < delta_ms < 600_000.0:
                    recent_step_ms.append(delta_ms)
            usage = payload.get("usage")
            if isinstance(usage, Mapping):
                # Prefer explicit single-call watermark; otherwise estimate by
                # dividing cumulative turn input by observed LLM step count so
                # multi-step turns never masquerade as a giant single prompt.
                raw_last = usage.get("last_call_input_tokens")
                candidate_single: Optional[int] = None
                if isinstance(raw_last, int) and not isinstance(raw_last, bool) and raw_last > 0:
                    candidate_single = raw_last
                else:
                    inp = usage.get("input") or usage.get("input_tokens")
                    if isinstance(inp, int) and not isinstance(inp, bool) and inp > 0:
                        candidate_single = inp // max(1, turn_llm_steps)
                if candidate_single is not None:
                    if last_tokens is not None and last_tokens >= COMPACTION_DROP_MIN_TOKENS:
                        if (last_tokens - candidate_single) >= COMPACTION_DROP_MIN_TOKENS and (
                            last_tokens - candidate_single
                        ) / last_tokens >= COMPACTION_DROP_RATIO:
                            if saw_explicit_compaction_since_usage:
                                saw_explicit_compaction_since_usage = False
                            else:
                                compactions += 1
                        elif candidate_single > last_tokens:
                            saw_explicit_compaction_since_usage = False
                    last_tokens = candidate_single
                cached = usage.get("cached") or usage.get("cache_read_input_tokens") or 0
                if (
                    isinstance(cached, int)
                    and not isinstance(cached, bool)
                    and last_tokens
                    and last_tokens > 0
                ):
                    total_in_raw = usage.get("input") or usage.get("input_tokens") or last_tokens
                    denom = (
                        total_in_raw
                        if isinstance(total_in_raw, int)
                        and not isinstance(total_in_raw, bool)
                        and total_in_raw > 0
                        else last_tokens
                    )
                    last_cache_ratio = min(1.0, max(0.0, cached / denom))

    idle_s = (
        0.0
        if turn_in_flight or last_completed_wall is None
        else max(0.0, wall - last_completed_wall)
    )
    avg_ms = sum(recent_step_ms) / len(recent_step_ms) if recent_step_ms else None
    baseline_ms = sum(baseline_samples) / len(baseline_samples) if baseline_samples else None
    return EfficiencySnapshot(
        efficiency_state="healthy",
        last_call_input_tokens=last_tokens,
        last_call_cache_hit_ratio=last_cache_ratio,
        compaction_count=compactions,
        avg_recent_step_llm_ms=avg_ms,
        baseline_step_llm_ms=baseline_ms,
        idle_seconds=idle_s,
        turn_in_flight=turn_in_flight,
    )
