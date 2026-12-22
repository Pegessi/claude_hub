"""O(1) pure in-memory streaming efficiency monitor for live Chat and Subagent turns.

Tracks three orthogonal dimensions with zero extra LLM calls and zero disk IO:

1. **Single-call context watermark & cache health**: tracks ``last_call_input_tokens``
   (single API request prompt size, distinct from cumulative multi-step sums),
   verified effective compaction counts, robust median step TTFT (excluding
   capacity queues, retries, startup IO, and human approval waits), and session
   idle duration.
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
from typing import Any, Deque, Dict, List, Literal, Mapping, Optional, Set, Tuple

from ..models.agent_stream import (
    AgentStreamEvent,
    AgentStreamEventType,
)
from .efficiency_hydration import (
    BANNER_COMPACTION_COUNT_THRESHOLD as BANNER_COMPACTION_COUNT_THRESHOLD,
)
from .efficiency_hydration import BANNER_HEALTHY_CACHE_HIT_RATIO as BANNER_HEALTHY_CACHE_HIT_RATIO
from .efficiency_hydration import BANNER_HEAVY_CONTEXT_TOKENS as BANNER_HEAVY_CONTEXT_TOKENS
from .efficiency_hydration import BANNER_IDLE_CONTEXT_TOKENS as BANNER_IDLE_CONTEXT_TOKENS
from .efficiency_hydration import BANNER_IDLE_SECONDS as BANNER_IDLE_SECONDS
from .efficiency_hydration import BANNER_LOW_CACHE_HIT_RATIO as BANNER_LOW_CACHE_HIT_RATIO
from .efficiency_hydration import BANNER_SLOW_STEP_ABS_MS as BANNER_SLOW_STEP_ABS_MS
from .efficiency_hydration import BANNER_SLOW_STEP_MIN_MS as BANNER_SLOW_STEP_MIN_MS
from .efficiency_hydration import BANNER_SLOW_STEP_RATIO as BANNER_SLOW_STEP_RATIO
from .efficiency_hydration import COMPACTION_DEDUPE_SECONDS as COMPACTION_DEDUPE_SECONDS
from .efficiency_hydration import COMPACTION_DROP_MIN_TOKENS as COMPACTION_DROP_MIN_TOKENS
from .efficiency_hydration import COMPACTION_DROP_RATIO as COMPACTION_DROP_RATIO
from .efficiency_hydration import (
    EXPLICIT_COMPACTION_CONFIRM_MIN_TOKENS as EXPLICIT_COMPACTION_CONFIRM_MIN_TOKENS,
)
from .efficiency_hydration import (
    EXPLICIT_COMPACTION_CONFIRM_RATIO as EXPLICIT_COMPACTION_CONFIRM_RATIO,
)
from .efficiency_hydration import BannerReason as BannerReason
from .efficiency_hydration import EfficiencyNudge as EfficiencyNudge
from .efficiency_hydration import EfficiencySnapshot as EfficiencySnapshot
from .efficiency_hydration import EfficiencyState as EfficiencyState
from .efficiency_hydration import MainChatBannerState as MainChatBannerState
from .efficiency_hydration import NudgeCategory as NudgeCategory
from .efficiency_hydration import _extract_single_call_usage as _extract_single_call_usage
from .efficiency_hydration import (
    compute_median_ms,
)
from .efficiency_hydration import evaluate_main_chat_banner as evaluate_main_chat_banner
from .efficiency_hydration import extract_single_call_metadata as _extract_single_call_metadata
from .efficiency_hydration import hydrate_snapshot_from_events as hydrate_snapshot_from_events
from .model_context_profiles import (
    DEFAULT_CACHE_TTL_SECONDS,
)
from .model_context_profiles import ModelContextProfile as ModelContextProfile
from .model_context_profiles import resolve_model_context_profile as resolve_model_context_profile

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

# Pending MASO condensation latch expires if no token drop arrives within 10m.
_PENDING_COMPACTION_MAX_AGE_SECONDS = 600.0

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
    _pending_compaction_baseline: Optional[int] = None
    _pending_compaction_mono: Optional[float] = None
    _pending_compaction_turns_left: int = 0
    last_activity_at: float = field(default_factory=time.monotonic)
    last_activity_wall_at: float = field(default_factory=time.time)
    last_turn_completed_wall_at: Optional[float] = None
    baseline_step_llm_ms: Optional[float] = None
    _recent_step_llm_ms: Deque[float] = field(default_factory=lambda: deque(maxlen=6))
    _baseline_samples: List[float] = field(default_factory=list)
    _seen_files_session: Set[str] = field(default_factory=set)
    _consecutive_slow_turns: int = 0
    _detected_cache_ttl_seconds: Optional[float] = None
    _detected_context_window: Optional[int] = None
    _last_model: Optional[str] = None

    # Active-turn state.
    turn_in_flight: bool = False
    _saw_single_call_this_turn: bool = False
    _turn_started_at: Optional[float] = None
    _llm_wait_started_at: Optional[float] = None
    _last_recorded_step_key: Optional[str] = None
    _last_step_sample_wall_clock: bool = False
    _turn_step_ttft_ms: List[float] = field(default_factory=list)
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

    @property
    def saw_single_call_this_turn(self) -> bool:
        """Whether single-call prompt tokens were observed during the latest turn."""
        return self._saw_single_call_this_turn

    # ── lifecycle hooks ──────────────────────────────────────────────────

    def seed_from_snapshot(self, snap: EfficiencySnapshot) -> None:
        """Prewarm cross-turn history after tailer rebuild or restart (fixes Bug 8)."""
        if self.last_call_input_tokens is None and snap.last_call_input_tokens is not None:
            self.last_call_input_tokens = snap.last_call_input_tokens
        if self.last_call_cache_hit_ratio is None and snap.last_call_cache_hit_ratio is not None:
            self.last_call_cache_hit_ratio = snap.last_call_cache_hit_ratio
        if snap.compaction_count > self.compaction_count:
            self.compaction_count = snap.compaction_count
        if self.baseline_step_llm_ms is None and snap.baseline_step_llm_ms is not None:
            self.baseline_step_llm_ms = snap.baseline_step_llm_ms
            if not self._baseline_samples:
                self._baseline_samples = [snap.baseline_step_llm_ms]
        if not self._recent_step_llm_ms and snap.avg_recent_step_llm_ms is not None:
            self._recent_step_llm_ms.append(snap.avg_recent_step_llm_ms)
        if (
            not self.turn_in_flight
            and self.last_turn_completed_wall_at is None
            and snap.last_activity_wall_at is not None
        ):
            self.last_turn_completed_wall_at = snap.last_activity_wall_at
            self.last_activity_wall_at = snap.last_activity_wall_at
        if self._last_model is None and snap.model:
            self._last_model = snap.model
        if self._detected_context_window is None and snap.context_window:
            self._detected_context_window = snap.context_window
        if (
            self._detected_cache_ttl_seconds is None
            and snap.cache_ttl_seconds > 0
            and snap.cache_ttl_seconds != DEFAULT_CACHE_TTL_SECONDS
        ):
            self._detected_cache_ttl_seconds = snap.cache_ttl_seconds
        if snap.consecutive_slow_turns > self._consecutive_slow_turns:
            self._consecutive_slow_turns = snap.consecutive_slow_turns

    def on_turn_started(
        self,
        *,
        now_mono: Optional[float] = None,
        now_wall: Optional[float] = None,
        start_llm_wait: bool = True,
    ) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        self.turn_in_flight = True
        self._saw_single_call_this_turn = False
        self._turn_started_at = now
        self._llm_wait_started_at = now if start_llm_wait else None
        self._last_recorded_step_key = None
        self._last_step_sample_wall_clock = False
        self._turn_step_ttft_ms = []
        self.last_activity_at = now
        self.last_activity_wall_at = wall
        self.first_call_input_tokens = None
        self.peak_call_input_tokens = None
        self._reset_turn_windows()

    def mark_prompt_sent(
        self,
        *,
        now_mono: Optional[float] = None,
        now_wall: Optional[float] = None,
    ) -> None:
        """Start first-step TTFT timing after prefix IO and subprocess spawn complete."""
        now = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        if (
            self.turn_in_flight
            and self._llm_wait_started_at is None
            and self._step_counter == 0
            and not self._turn_step_ttft_ms
        ):
            self._llm_wait_started_at = now
        self.last_activity_at = now
        self.last_activity_wall_at = wall

    def on_turn_completed(
        self, *, now_mono: Optional[float] = None, now_wall: Optional[float] = None
    ) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall
        self._finalize_current_step(now)
        turn_med = compute_median_ms(self._turn_step_ttft_ms)
        if turn_med is not None:
            is_slow_turn = turn_med >= BANNER_SLOW_STEP_ABS_MS or (
                self.baseline_step_llm_ms is not None
                and self.baseline_step_llm_ms > 0
                and turn_med >= BANNER_SLOW_STEP_MIN_MS
                and turn_med >= self.baseline_step_llm_ms * BANNER_SLOW_STEP_RATIO
            )
            self._consecutive_slow_turns = (self._consecutive_slow_turns + 1) if is_slow_turn else 0
        if self._pending_compaction_baseline is not None:
            self._pending_compaction_turns_left -= 1
            if self._pending_compaction_turns_left <= 0:
                self._pending_compaction_baseline = None
                self._pending_compaction_mono = None
        self.turn_in_flight = False
        self._llm_wait_started_at = None
        self._last_step_sample_wall_clock = False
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
        meta = _extract_single_call_metadata(record, effective_agent, main_thread_id=main_thread_id)
        if meta.model:
            self._last_model = meta.model
        if meta.detected_cache_ttl_seconds is not None:
            self._detected_cache_ttl_seconds = meta.detected_cache_ttl_seconds
        if meta.detected_context_window is not None:
            self._detected_context_window = meta.detected_context_window
        if meta.is_pending_compaction:
            self.record_pending_compaction(now_mono=now)
        elif meta.is_compaction:
            self.record_compaction(now_mono=now, explicit=True)
        if meta.native_ttft_ms is not None:
            self._record_native_ttft_ms(meta.native_ttft_ms)
        if meta.input_tokens is not None:
            self.record_single_call_usage(
                meta.input_tokens,
                cache_hit_ratio=meta.cache_hit_ratio,
                now_mono=now,
                now_wall=wall,
            )

    def record_pending_compaction(self, *, now_mono: Optional[float] = None) -> None:
        """Latch an optimistic provider condensation signal awaiting token-drop proof.

        MASO can emit ``context_condensed`` without an error field even when
        condensation timed out or did not reduce prompt size. Requiring a real
        subsequent drop (>=15% AND >=15K) eliminates false compaction drift.
        """
        now = time.monotonic() if now_mono is None else now_mono
        if self._pending_compaction_baseline is not None:
            # Already latched (e.g. raw + normalized STATUS double-path).
            return
        if self.last_call_input_tokens is not None and self.last_call_input_tokens > 0:
            self._pending_compaction_baseline = self.last_call_input_tokens
            self._pending_compaction_mono = now
            self._pending_compaction_turns_left = 2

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

        # 1. Resolve any pending optimistic compaction latch (MASO context_condensed).
        handled_pending = False
        if self._pending_compaction_baseline is not None:
            base = self._pending_compaction_baseline
            age = (
                (now - self._pending_compaction_mono)
                if self._pending_compaction_mono is not None
                else 0.0
            )
            self._pending_compaction_baseline = None
            self._pending_compaction_mono = None
            self._pending_compaction_turns_left = 0
            if age <= _PENDING_COMPACTION_MAX_AGE_SECONDS and base > 0:
                drop = base - input_tokens
                if (
                    drop >= EXPLICIT_COMPACTION_CONFIRM_MIN_TOKENS
                    and (drop / base) >= EXPLICIT_COMPACTION_CONFIRM_RATIO
                ):
                    self.record_compaction(now_mono=now, explicit=False)
                    handled_pending = True

        # 2. Fallback implicit drop detection for providers without explicit signals.
        if (
            not handled_pending
            and prev is not None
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
        self._saw_single_call_this_turn = True
        if self.peak_call_input_tokens is None or input_tokens > self.peak_call_input_tokens:
            self.peak_call_input_tokens = input_tokens
        if cache_hit_ratio is not None:
            self.last_call_cache_hit_ratio = min(1.0, max(0.0, float(cache_hit_ratio)))
        self.last_activity_at = now
        self.last_activity_wall_at = wall

    def _record_step_llm_latency(
        self,
        now: float,
        *,
        waiting_for_capacity: bool,
        step_key: Optional[str] = None,
    ) -> None:
        if waiting_for_capacity:
            self._llm_wait_started_at = None
            return
        if self._llm_wait_started_at is None:
            return
        if step_key and step_key == self._last_recorded_step_key:
            self._llm_wait_started_at = None
            return
        elapsed_ms = max(0.0, (now - self._llm_wait_started_at) * 1000.0)
        self._llm_wait_started_at = None
        if step_key:
            self._last_recorded_step_key = step_key
        if elapsed_ms <= 0.0:
            return
        self._recent_step_llm_ms.append(elapsed_ms)
        self._turn_step_ttft_ms.append(elapsed_ms)
        self._last_step_sample_wall_clock = True
        if len(self._baseline_samples) < 4:
            self._baseline_samples.append(elapsed_ms)
            self.baseline_step_llm_ms = compute_median_ms(self._baseline_samples)

    def _record_native_ttft_ms(self, ttft_ms: float) -> None:
        """Adopt provider-native TTFT (e.g. MASO ``post_llm_response.ttft_ms``)."""
        if ttft_ms <= 0.0:
            return
        self._llm_wait_started_at = None
        if self._last_step_sample_wall_clock and self._recent_step_llm_ms:
            self._recent_step_llm_ms[-1] = ttft_ms
            if self._turn_step_ttft_ms:
                self._turn_step_ttft_ms[-1] = ttft_ms
            if self._baseline_samples and len(self._baseline_samples) <= 4:
                self._baseline_samples[-1] = ttft_ms
        else:
            self._recent_step_llm_ms.append(ttft_ms)
            self._turn_step_ttft_ms.append(ttft_ms)
            if len(self._baseline_samples) < 4:
                self._baseline_samples.append(ttft_ms)
        self._last_step_sample_wall_clock = False
        if self._baseline_samples:
            self.baseline_step_llm_ms = compute_median_ms(self._baseline_samples)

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
            status_text = str(payload.get("text") or "").strip().lower()
            if provider_status == "context_condensed":
                if not payload.get("error") and "failed" not in status_text:
                    self.record_pending_compaction(now_mono=now)
            elif provider_status in {"context_compacted", "compact_boundary", "compacted"}:
                if not payload.get("error") and "failed" not in status_text:
                    self.record_compaction(now_mono=now, explicit=True)
            elif provider_status in {"queued", "retrying", "queue/status", "provider/reconnecting"}:
                self._llm_wait_started_at = None
            return None

        if event.type == AgentStreamEventType.APPROVAL_REQUIRED:
            # Human approval/question wait is not LLM wait.
            self._llm_wait_started_at = None
            self.last_activity_at = now
            self.last_activity_wall_at = wall
            return None

        if event.type == AgentStreamEventType.APPROVAL_RESOLVED:
            # Codex `request_user_input` emits TOOL_CALL_STARTED + APPROVAL_REQUIRED
            # without a matching TOOL_CALL_COMPLETED; release its open call here.
            call_id = str(event.call_id or payload.get("tool_call_id") or "")
            removed = self._open_calls.pop(call_id, None) if call_id else None
            if not self._open_calls and self.turn_in_flight:
                if removed is not None or self._llm_wait_started_at is None:
                    self._llm_wait_started_at = now
                self._finalize_current_step(now)
            self.last_activity_at = now
            self.last_activity_wall_at = wall
            return None

        if event.type in (AgentStreamEventType.TEXT_DELTA, AgentStreamEventType.THINKING_DELTA):
            self._record_step_llm_latency(
                now,
                waiting_for_capacity=waiting_for_capacity,
                step_key=event.message_id,
            )
            self.last_activity_at = now
            self.last_activity_wall_at = wall
            return None

        if event.type == AgentStreamEventType.TOOL_CALL_STARTED:
            if not self.turn_in_flight:
                self.on_turn_started(now_mono=now, now_wall=wall)
            nudge: Optional[EfficiencyNudge] = None
            raw_step_id = payload.get("step_id")
            step_key = event.message_id or (str(raw_step_id) if raw_step_id is not None else None)
            if not self._open_calls:
                self._record_step_llm_latency(
                    now,
                    waiting_for_capacity=waiting_for_capacity,
                    step_key=step_key,
                )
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
            raw_model = payload.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                self._last_model = raw_model.strip()
            usage = payload.get("usage")
            if isinstance(usage, Mapping):
                u_model = usage.get("model")
                if isinstance(u_model, str) and u_model.strip():
                    self._last_model = u_model.strip()
                explicit_last = usage.get("last_call_input_tokens")
                if (
                    isinstance(explicit_last, int)
                    and not isinstance(explicit_last, bool)
                    and explicit_last > 0
                ):
                    raw_ratio = usage.get("last_call_cache_hit_ratio")
                    ratio = (
                        float(raw_ratio)
                        if isinstance(raw_ratio, (int, float))
                        and not isinstance(raw_ratio, bool)
                        and 0.0 <= float(raw_ratio) <= 1.0
                        else None
                    )
                    self.record_single_call_usage(
                        explicit_last,
                        cache_hit_ratio=ratio,
                        now_mono=now,
                        now_wall=wall,
                    )
                elif (
                    not self._saw_single_call_this_turn
                    and self._tool_calls_total == 0
                    and self.agent_type.lower() != "cursor"
                    and not ("children" in usage and "main" not in usage)
                ):
                    # Strictly 0-tool turns (1 LLM call): safe to adopt turn usage.input
                    # without stale Turn N-1 carry-over or 1-tool (2-step) 2x inflation.
                    inp = usage.get("input") or usage.get("input_tokens")
                    if isinstance(inp, int) and not isinstance(inp, bool) and inp > 0:
                        cached = usage.get("cached") or usage.get("cache_read_input_tokens")
                        ratio = (
                            min(1.0, max(0.0, cached / inp))
                            if isinstance(cached, int)
                            and not isinstance(cached, bool)
                            and cached >= 0
                            else None
                        )
                        self.record_single_call_usage(
                            inp, cache_hit_ratio=ratio, now_mono=now, now_wall=wall
                        )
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
        median_ms = compute_median_ms(tuple(self._recent_step_llm_ms))
        sample_count = len(self._recent_step_llm_ms) if self._recent_step_llm_ms else None
        idle_ref = (
            self.last_turn_completed_wall_at
            if self.last_turn_completed_wall_at is not None
            else self.last_activity_wall_at
        )
        idle_s = 0.0 if self.turn_in_flight else max(0.0, wall - idle_ref)
        metering_unavailable = (
            self.agent_type.lower() == "cursor"
            and self.last_call_input_tokens is None
            and self.last_turn_completed_wall_at is not None
        )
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
            avg_recent_step_llm_ms=median_ms,
            baseline_step_llm_ms=self.baseline_step_llm_ms,
            idle_seconds=idle_s,
            turn_in_flight=self.turn_in_flight,
            recent_steps_brief=tuple(self._recent_steps_brief),
            last_activity_wall_at=idle_ref,
            cache_ttl_seconds=(
                self._detected_cache_ttl_seconds
                if self._detected_cache_ttl_seconds is not None
                else DEFAULT_CACHE_TTL_SECONDS
            ),
            metering_unavailable=metering_unavailable,
            step_latency_sample_count=sample_count,
            consecutive_slow_turns=self._consecutive_slow_turns,
            model=self._last_model,
            context_window=self._detected_context_window,
        )
