"""Read-only Git, worktree, parent-stream, and Workspace memory context for strict review."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import signal
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Sequence

from ...models.goal_run import (
    GOAL_STRICT_REVIEW_MAX_ROUNDS,
    TERMINAL_GOAL_STATUSES,
    GoalBlockedReason,
    GoalCheckpoint,
    GoalDispatchState,
    GoalRun,
    GoalRunStatus,
    GoalStrictReviewFinding,
)

logger = logging.getLogger(__name__)

_WORKTREE_MARKER_SEG_RE = re.compile(r"^(?:[A-Za-z0-9._-]+_worktrees?|worktrees)$")
_WORKTREE_PATH_RE = re.compile(
    r"(/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/"
    r"(?:[A-Za-z0-9._-]+_worktrees?|worktrees)"
    r"/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*)"
)
_GIT_C_PATH_RE = re.compile(r"\bgit\s+-C\s+['\"]?(/[A-Za-z0-9._/-]+)['\"]?")
_CD_PATH_RE = re.compile(r"(?:^|&&|;|\|\|)\s*cd\s+['\"]?(/[A-Za-z0-9._/-]+)['\"]?")
_GOAL_CHECKPOINT_STRIP_RE = re.compile(
    r"<goal-checkpoint>\s*\{.*?\}\s*</goal-checkpoint>",
    re.IGNORECASE | re.DOTALL,
)
_GOAL_STATUS_STRIP_RE = re.compile(
    r"<goal-status\b[^>]*>.*?</goal-status>",
    re.IGNORECASE | re.DOTALL,
)
_VERIFICATION_CMD_RE = re.compile(
    r"(?:^|[\s/&;|])(?:pytest|verify\.sh|pnpm\s+(?:test|run\s+(?:test|lint|typecheck|build))|"
    r"npm\s+(?:test|run\s+(?:test|lint|typecheck|build))|vitest|jest|mypy|pyright|"
    r"ruff\s+check|black\s+--check|isort\s+--check|eslint|vue-tsc|tsc\b|"
    r"cargo\s+(?:test|check)|go\s+test|ctest|make\s+test)\b",
    re.IGNORECASE,
)
_EXIT_CODE_TEXT_RE = re.compile(
    r"(?:Command exited with code|exit(?:ed)?(?:\s+with)?\s+code:?|returncode[=:]\s*)(-?\d+)",
    re.IGNORECASE,
)
_DEFAULT_REVIEW_TIMEOUT_SECONDS = 900.0
_LARGE_DIFF_REVIEW_TIMEOUT_SECONDS = 1800.0
_LARGE_DIFF_FILE_THRESHOLD = 20
_LARGE_DIFF_LINE_THRESHOLD = 1000
_MAX_ASSISTANT_EXCERPT_CHARS = 12_000
_MAX_RE_REVIEW_AUTHOR_RESPONSE_CHARS = 2_000
_GIT_CMD_TIMEOUT_SECONDS = 3.0
_MAX_GIT_STDOUT_BYTES = 256 * 1024
_MAX_GIT_STDERR_BYTES = 64 * 1024
_MAX_GIT_SUMMARY_CHARS = 6_000
_MAX_LESSONS_CHARS = 1_200
_MAX_REVIEW_MD_BYTES = 8_192
_MAX_REVIEW_MD_CHARS = 2_000
_MAX_USER_INTENT_CHARS = 1_500
_MAX_VERIFICATION_SUMMARY_CHARS = 1_000
_PROTECTED_BRANCHES = frozenset({"main", "master", "develop", "HEAD"})


class _GitOutputOverflow(Exception):
    """Raised when a git subprocess stream exceeds its byte cap."""


@dataclass(frozen=True)
class StrictReviewOutcome:
    verdict: str  # "PASS" | "BLOCK"
    summary: str
    findings: list[GoalStrictReviewFinding]
    reviewer_provider: str
    reviewer_model: str | None = None
    reviewer_subagent_id: str | None = None
    reviewer_tab_id: str | None = None
    reviewed_scope: str | None = None
    reviewed_head_sha: str | None = None


@dataclass(frozen=True)
class StrictReviewContext:
    """Read-only situational context collected for the reviewer subagent."""

    primary_cwd: str
    referenced_worktrees: list[str] = field(default_factory=list)
    is_git_repo: bool = False
    git_summary: str = ""
    workspace_id: str | None = None
    lessons_summary: str = ""
    review_md_excerpt: str = ""
    user_intent_summary: str = ""
    verification_commands_summary: str = ""
    incremental_diff_summary: str = ""
    reviewed_scope: str = ""
    reviewed_head_sha: str = ""
    diff_files_count: int = 0
    diff_lines_count: int = 0

    def render_prompt_block(self) -> str:
        sections: list[str] = []
        if self.user_intent_summary:
            sections.append(
                "Original User Intent (objective context from parent conversation):\n"
                f"{self.user_intent_summary}"
            )
        if self.referenced_worktrees:
            sections.append(
                "Detected referenced feature worktree(s): "
                + ", ".join(self.referenced_worktrees)
                + f" (primary inspection root: {self.primary_cwd})"
            )
        if self.git_summary:
            sections.append(f"Situational Git / Workspace Snapshot:\n{self.git_summary}")
        if self.incremental_diff_summary:
            sections.append(
                "Incremental Commits & Diff Since Previous Review Round:\n"
                f"{self.incremental_diff_summary}"
            )
        if self.verification_commands_summary:
            sections.append(
                "Observed Verification Commands & Exit Statuses (from parent session):\n"
                f"{self.verification_commands_summary}"
            )
        if self.lessons_summary:
            sections.append(
                "Workspace Review Checkpoints (verify these lessons against the Objective and diff):\n"
                f"{self.lessons_summary}"
            )
        if self.review_md_excerpt:
            sections.append(f"Repository REVIEW.md Guidance Excerpt:\n{self.review_md_excerpt}")
        if not sections:
            return ""
        return "\n\n".join(sections) + "\n"


def resolve_strict_review_timeout_seconds(
    context: StrictReviewContext | None = None,
) -> float:
    """Resolve strict review timeout, scaling up to 1800s for large diffs (>20 files or >1000 lines)."""
    raw_base = os.environ.get("CLAUDE_HUB_STRICT_REVIEW_TIMEOUT_SECONDS", "").strip()
    raw_large = os.environ.get("CLAUDE_HUB_STRICT_REVIEW_LARGE_TIMEOUT_SECONDS", "").strip()
    try:
        base_timeout = float(raw_base) if raw_base else _DEFAULT_REVIEW_TIMEOUT_SECONDS
    except ValueError:
        base_timeout = _DEFAULT_REVIEW_TIMEOUT_SECONDS
    try:
        large_timeout = float(raw_large) if raw_large else _LARGE_DIFF_REVIEW_TIMEOUT_SECONDS
    except ValueError:
        large_timeout = _LARGE_DIFF_REVIEW_TIMEOUT_SECONDS
    base_timeout = max(30.0, base_timeout)
    large_timeout = max(base_timeout, large_timeout)
    if context is not None and (
        context.diff_files_count > _LARGE_DIFF_FILE_THRESHOLD
        or context.diff_lines_count > _LARGE_DIFF_LINE_THRESHOLD
    ):
        return large_timeout
    return base_timeout


@dataclass(frozen=True)
class ReviewContinuationDecision:
    """Objective continuation decision after a blocking cross-review round."""

    should_continue: bool
    reason: Literal["continue", "converging_grace", "impasse", "max_rounds"]
    effective_max_rounds: int
    status_note: str


StrictReviewerCallback = Callable[[GoalRun, str, int], Awaitable[StrictReviewOutcome]]


async def _read_stream_bounded(
    stream: asyncio.StreamReader | None, max_bytes: int = _MAX_GIT_STDOUT_BYTES
) -> bytes:
    if stream is None:
        return b""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(min(4096, max_bytes - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise _GitOutputOverflow(f"git stream output exceeded {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


async def _run_git_command(
    target_cwd: str,
    *args: str,
    timeout: float = _GIT_CMD_TIMEOUT_SECONDS,
    max_stdout_bytes: int = _MAX_GIT_STDOUT_BYTES,
) -> tuple[int, str]:
    """Run a bounded read-only git command without touching index locks or hanging on grandchild pipes."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            target_cwd,
            "--no-optional-locks",
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        return 1, ""
    timed_out = False
    overflowed = False
    needs_pg_kill = False
    stdout_bytes = b""
    try:
        async with asyncio.timeout(timeout):
            stdout_task = asyncio.create_task(_read_stream_bounded(proc.stdout, max_stdout_bytes))
            stderr_task = asyncio.create_task(
                _read_stream_bounded(proc.stderr, _MAX_GIT_STDERR_BYTES)
            )
            try:
                stdout_bytes, _, _ = await asyncio.gather(stdout_task, stderr_task, proc.wait())
            finally:
                for reader_task in (stdout_task, stderr_task):
                    if not reader_task.done():
                        reader_task.cancel()
                await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
    except _GitOutputOverflow:
        overflowed = True
        needs_pg_kill = True
    except (asyncio.TimeoutError, TimeoutError):
        timed_out = True
        needs_pg_kill = True
    except asyncio.CancelledError:
        needs_pg_kill = True
        raise
    finally:
        if needs_pg_kill or proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            with contextlib.suppress(Exception):
                transport.close()
    if timed_out:
        return 124, ""
    if overflowed:
        return 1, ""
    return (proc.returncode or 0), stdout_bytes.decode("utf-8", errors="replace").strip()


@dataclass(frozen=True)
class _WorktreeCandidateProbe:
    deepest_dir: str
    marker_dir: str
    fallback_slot_dir: str


@dataclass(frozen=True)
class _ParentTabFacts:
    user_intent_summary: str = ""
    recent_activity_dirs: list[str] = field(default_factory=list)
    worktree_mentions: list[str] = field(default_factory=list)
    verification_commands_summary: str = ""


def _resolve_worktree_probe_from_match(raw_match: str) -> _WorktreeCandidateProbe | None:
    candidate = raw_match.rstrip(".,;:)'\"`]")
    if not candidate.startswith("/"):
        return None
    try:
        full_path = Path(candidate).expanduser()
        parts = full_path.parts
        marker_idx = -1
        for idx, part in enumerate(parts):
            if idx > 0 and _WORKTREE_MARKER_SEG_RE.match(part):
                marker_idx = idx
                break
        if marker_idx < 0 or marker_idx + 1 >= len(parts):
            return None
        marker_path = Path(*parts[: marker_idx + 1])
        if not marker_path.is_dir():
            return None
        resolved_marker = str(marker_path.resolve())
        first_child = Path(*parts[: marker_idx + 2])
        if not first_child.is_dir():
            return None
        fallback_slot = first_child
        if marker_path.name == "worktrees" and marker_idx + 2 < len(parts):
            second_child = Path(*parts[: marker_idx + 3])
            if second_child.is_dir():
                fallback_slot = second_child
        # Walk up from full_path to find the deepest existing directory at or below first_child.
        probe_dir = full_path
        while len(probe_dir.parts) >= len(first_child.parts):
            if probe_dir.is_dir():
                return _WorktreeCandidateProbe(
                    deepest_dir=str(probe_dir.resolve()),
                    marker_dir=resolved_marker,
                    fallback_slot_dir=str(fallback_slot.resolve()),
                )
            probe_dir = probe_dir.parent
        return None
    except OSError:
        return None


def _detect_referenced_worktrees_sync(
    cwd: str,
    *,
    objective: str,
    assistant_text: str,
    checkpoint: GoalCheckpoint | None,
    include_cwd: bool = False,
    extra_mentions: Sequence[str] = (),
) -> tuple[list[_WorktreeCandidateProbe], list[str], str]:
    """Detect referenced *_worktree/<slug> and worktrees/[<repo>/]<slug> directories off-loop."""
    checkpoint_blob = (
        checkpoint.model_dump_json(exclude={"turn_id", "created_at"})
        if checkpoint is not None
        else ""
    )
    extra_blob = "\n".join(extra_mentions)
    corpus = f"{checkpoint_blob}\n{assistant_text}\n{objective}\n{extra_blob}"
    try:
        resolved_cwd = str(Path(cwd).expanduser().resolve()) if cwd else ""
    except OSError:
        resolved_cwd = cwd
    probes: list[_WorktreeCandidateProbe] = []
    seen_deepest: set[str] = set()
    for raw_match in _WORKTREE_PATH_RE.findall(corpus):
        probe = _resolve_worktree_probe_from_match(raw_match)
        if probe is None or probe.deepest_dir in seen_deepest:
            continue
        seen_deepest.add(probe.deepest_dir)
        probes.append(probe)
        if len(probes) >= 6:
            break

    existing_dirs: list[str] = []
    if cwd:
        try:
            if Path(cwd).expanduser().is_dir():
                existing_dirs.append(cwd)
        except OSError:
            pass
    return probes, existing_dirs, resolved_cwd


async def _verify_worktree_probes(
    probes: Sequence[_WorktreeCandidateProbe],
    resolved_cwd: str,
    *,
    include_cwd: bool = False,
    allow_unverified_for_push_guard: bool = False,
) -> list[str]:
    """Filter candidate worktree paths with ``git rev-parse --show-toplevel``."""
    verified: list[str] = []
    for probe in probes:
        rc, toplevel = await _run_git_command(probe.deepest_dir, "rev-parse", "--show-toplevel")
        resolved_target: str | None = None
        if rc == 0 and toplevel:
            try:
                top_path = Path(toplevel).expanduser().resolve()
                marker_path = Path(probe.marker_dir)
                if marker_path in top_path.parents:
                    resolved_target = str(top_path)
            except OSError:
                resolved_target = None
        if resolved_target is None and allow_unverified_for_push_guard:
            resolved_target = probe.fallback_slot_dir
        if resolved_target and (include_cwd or resolved_target != resolved_cwd):
            if resolved_target not in verified:
                verified.append(resolved_target)
        if len(verified) >= 3:
            break
    return verified


def _extract_existing_dir_sync(raw_path: str) -> str | None:
    cleaned = raw_path.strip().rstrip(".,;:)'\"`]")
    if not cleaned.startswith("/"):
        return None
    try:
        p = Path(cleaned).expanduser()
        if p.is_dir():
            return str(p.resolve())
        if p.parent.is_dir():
            return str(p.parent.resolve())
    except OSError:
        return None
    return None


def _collect_parent_tab_facts_sync(
    tab_id: str | None,
    *,
    objective: str = "",
) -> _ParentTabFacts:
    """Read objective facts (user intent, recent tool dirs, verification commands) from parent Chat stream."""
    if not tab_id:
        return _ParentTabFacts()
    try:
        from ..agent_stream.interrupted_turn import (
            clean_user_prompt_text,
            is_background_turn_metadata,
        )
        from ..agent_stream.store import AgentStreamStore

        store = AgentStreamStore("terminal-tabs", f"terminal-tab-{tab_id}")
        if not store.has_events():
            return _ParentTabFacts()
        user_turns = list(store.iter_events(kind="turn_started"))
        user_prompts: list[str] = []
        norm_obj = " ".join(objective.split()).lower()
        for ev in user_turns:
            payload = ev.payload if isinstance(ev.payload, dict) else {}
            nested_meta = payload.get("metadata")
            meta: dict[str, Any] = dict(nested_meta) if isinstance(nested_meta, dict) else {}
            for k in (
                "origin",
                "yields_to_user",
                "event_wake",
                "system_turn_kind",
                "scheduled_task_id",
            ):
                if k in payload and k not in meta:
                    meta[k] = payload[k]
            if meta.get("origin") == "goal" or is_background_turn_metadata(ev.turn_id, meta):
                continue
            raw_summary = payload.get("summary")
            if not isinstance(raw_summary, str) or not raw_summary.strip():
                continue
            cleaned = clean_user_prompt_text(raw_summary).strip()
            if not cleaned or " ".join(cleaned.split()).lower() == norm_obj:
                continue
            user_prompts.append(cleaned)

        user_intent = ""
        if user_prompts:
            first_msg = user_prompts[0][:800]
            if len(user_prompts) > 1 and user_prompts[-1] != user_prompts[0]:
                latest_msg = user_prompts[-1][:700]
                user_intent = (
                    f"- Initial request: {first_msg}\n" f"- Latest user instruction: {latest_msg}"
                )[:_MAX_USER_INTENT_CHARS]
            else:
                user_intent = first_msg[:_MAX_USER_INTENT_CHARS]

        # Inspect tail tool calls for recent directories, worktrees, and verification commands.
        pivot = store._read_tail_pivot(-1, 600)
        tail_since = pivot.stream_sequence if pivot is not None else -1
        tool_completed = list(store.iter_events(since=tail_since, kind="tool_call_completed"))[-80:]
        tool_started = list(store.iter_events(since=tail_since, kind="tool_call_started"))[-80:]
        started_args_by_id: dict[str, dict[str, Any]] = {}
        for ev in tool_started:
            cid = ev.call_id or (
                ev.payload.get("tool_call_id") if isinstance(ev.payload, dict) else None
            )
            args = ev.payload.get("args") if isinstance(ev.payload, dict) else None
            if isinstance(cid, str) and cid and isinstance(args, dict):
                started_args_by_id[cid] = args

        recent_dirs: list[str] = []
        worktree_mentions: list[str] = []
        verifications: list[str] = []

        def _record_path(raw_val: object) -> None:
            if not isinstance(raw_val, str) or not raw_val:
                return
            for wt_m in _WORKTREE_PATH_RE.findall(raw_val):
                if wt_m not in worktree_mentions:
                    worktree_mentions.append(wt_m)
            resolved_dir = _extract_existing_dir_sync(raw_val)
            if resolved_dir and resolved_dir not in recent_dirs:
                recent_dirs.append(resolved_dir)

        for ev in reversed(tool_completed):
            payload = ev.payload if isinstance(ev.payload, dict) else {}
            if payload.get("subagent_thread"):
                continue
            cid = ev.call_id or payload.get("tool_call_id")
            args = payload.get("args") if isinstance(payload.get("args"), dict) else None
            if not args and isinstance(cid, str):
                args = started_args_by_id.get(cid)
            if not isinstance(args, dict):
                continue
            for key in (
                "cwd",
                "workdir",
                "working_directory",
                "path",
                "file_path",
                "FilePath",
                "Path",
                "TargetFile",
                "DirectoryPath",
            ):
                _record_path(args.get(key))

            cmd_val = args.get("command") or args.get("cmd") or args.get("CommandLine")
            if isinstance(cmd_val, str) and cmd_val.strip():
                for wt_m in _WORKTREE_PATH_RE.findall(cmd_val):
                    if wt_m not in worktree_mentions:
                        worktree_mentions.append(wt_m)
                for rx in (_GIT_C_PATH_RE, _CD_PATH_RE):
                    for m in rx.findall(cmd_val):
                        _record_path(m)
                if len(verifications) < 8 and _VERIFICATION_CMD_RE.search(cmd_val):
                    one_line_cmd = " ".join(cmd_val.strip().split())[:200]
                    status_str = str(payload.get("status") or "completed")
                    exit_code: int | None = None
                    res = payload.get("result")
                    if isinstance(res, dict):
                        for ek in ("exit_code", "exitCode", "returncode"):
                            if isinstance(res.get(ek), int):
                                exit_code = int(res[ek])
                                break
                        if exit_code is None:
                            out_txt = str(
                                res.get("output") or res.get("stdout") or res.get("stderr") or ""
                            )
                            em = _EXIT_CODE_TEXT_RE.search(out_txt[:400])
                            if em:
                                with contextlib.suppress(ValueError):
                                    exit_code = int(em.group(1))
                    elif isinstance(res, str):
                        em = _EXIT_CODE_TEXT_RE.search(res[:400])
                        if em:
                            with contextlib.suppress(ValueError):
                                exit_code = int(em.group(1))
                    code_note = (
                        f"exit_code={exit_code}"
                        if exit_code is not None
                        else f"status={status_str}"
                    )
                    entry = f"- `{one_line_cmd}` ({code_note})"
                    if entry not in verifications:
                        verifications.append(entry)

        verifications.reverse()
        verification_summary = "\n".join(verifications)[:_MAX_VERIFICATION_SUMMARY_CHARS]
        return _ParentTabFacts(
            user_intent_summary=user_intent,
            recent_activity_dirs=recent_dirs[:12],
            worktree_mentions=worktree_mentions[:6],
            verification_commands_summary=verification_summary,
        )
    except Exception:
        logger.debug("Skipping parent tab stream inspection during strict review", exc_info=True)
        return _ParentTabFacts()


async def _resolve_recent_git_toplevels(
    recent_dirs: Sequence[str],
    *,
    base_cwd: str,
) -> list[str]:
    """Resolve verified Git repository toplevels from parent Tab recent tool directories."""
    if not recent_dirs:
        return []
    base_resolved = ""
    base_common = ""
    if base_cwd:
        with contextlib.suppress(OSError):
            base_resolved = str(Path(base_cwd).expanduser().resolve())
        rc_c, common_out = await _run_git_command(base_cwd, "rev-parse", "--git-common-dir")
        if rc_c == 0 and common_out:
            with contextlib.suppress(OSError):
                base_common = str(Path(base_cwd, common_out).resolve())

    toplevels: list[str] = []
    for cand_dir in recent_dirs:
        rc, top = await _run_git_command(cand_dir, "rev-parse", "--show-toplevel")
        if rc != 0 or not top:
            continue
        try:
            top_resolved = str(Path(top).expanduser().resolve())
        except OSError:
            continue
        if top_resolved in toplevels:
            continue
        if base_resolved:
            # Accept child repos under a non-Git container cwd (e.g. /workspace/worktrees/...)
            # or linked worktrees sharing the same --git-common-dir as base_cwd.
            is_under_base = Path(base_resolved) in Path(top_resolved).parents
            shares_common = False
            if base_common:
                rc_tc, top_common = await _run_git_command(
                    top_resolved, "rev-parse", "--git-common-dir"
                )
                if rc_tc == 0 and top_common:
                    with contextlib.suppress(OSError):
                        shares_common = str(Path(top_resolved, top_common).resolve()) == base_common
            if not is_under_base and not shares_common and base_common:
                continue
        toplevels.append(top_resolved)
        if len(toplevels) >= 3:
            break
    return toplevels


def invalidate_push_authorization(goal: GoalRun) -> bool:
    if not goal.strict_review_push_pending:
        goal.strict_review_push_target = None
        return False
    goal.strict_review_push_pending = False
    goal.strict_review_push_target = None
    if goal.strict_review and goal.status not in TERMINAL_GOAL_STATUSES:
        goal.strict_review_cycle += 1
        goal.strict_review_rounds = 0
        goal.strict_review_max_rounds = GOAL_STRICT_REVIEW_MAX_ROUNDS
        goal.strict_review_feedback = None
    return True


def block_unverifiable_push(goal: GoalRun, reason: str) -> GoalRun:
    goal.status = GoalRunStatus.BLOCKED
    goal.blocked_reason = GoalBlockedReason.STRICT_REVIEW_PUSH
    goal.strict_review_in_progress = False
    goal.dispatch_state = GoalDispatchState.IDLE
    goal.status_message = (
        f"Automatic branch push could not verify clean reviewed checkout ({reason}); "
        "push manually or steer the Goal"
    )
    return goal


async def inspect_push_candidate(
    goal: GoalRun, assistant_text: str
) -> tuple[str | None, str | None]:
    """Bind a reviewed push to one clean, non-protected checkout."""
    from ..ttyd_manager import ttyd_manager

    tab = ttyd_manager.get_tab(goal.tab_id)
    if tab is None:
        return None, "The Goal Chat is no longer available"
    cwd = str(tab.cwd or "")
    tab_facts = (
        _ParentTabFacts()
        if goal.strict_review_push_target
        else await asyncio.to_thread(
            _collect_parent_tab_facts_sync, goal.tab_id, objective=goal.objective
        )
    )
    probes, _, resolved_cwd = await asyncio.to_thread(
        _detect_referenced_worktrees_sync,
        cwd,
        objective="" if goal.strict_review_push_target else goal.objective,
        assistant_text=assistant_text,
        checkpoint=None if goal.strict_review_push_target else goal.checkpoint,
        include_cwd=True,
        extra_mentions=tab_facts.worktree_mentions,
    )
    referenced = await _verify_worktree_probes(
        probes,
        resolved_cwd,
        include_cwd=True,
        allow_unverified_for_push_guard=True,
    )
    if not goal.strict_review_push_target and not referenced and tab_facts.recent_activity_dirs:
        rc_cwd, inside_cwd = (
            await _run_git_command(cwd, "rev-parse", "--is-inside-work-tree") if cwd else (1, "")
        )
        if rc_cwd != 0 or inside_cwd.lower() != "true":
            recent_tops = await _resolve_recent_git_toplevels(
                tab_facts.recent_activity_dirs, base_cwd=cwd
            )
            referenced = recent_tops
    try:
        if goal.strict_review_push_target:
            approved_dir = goal.strict_review_push_target.rsplit("@", 1)[0]
            if any(str(Path(path).expanduser().resolve()) != approved_dir for path in referenced):
                return None, "Push turn referenced a different worktree"
            target = approved_dir
        else:
            resolved_referenced = list(
                dict.fromkeys(str(Path(path).expanduser().resolve()) for path in referenced)
            )
            if len(resolved_referenced) > 1:
                return None, "Multiple worktrees referenced; automatic push skipped"
            target = (
                str(
                    Path(resolved_referenced[0] if resolved_referenced else cwd)
                    .expanduser()
                    .resolve()
                )
                if cwd or resolved_referenced
                else ""
            )
    except OSError:
        return None, "Unable to resolve the checkout directory"
    if not target:
        return None, "No checkout directory is available"
    rc, inside = await _run_git_command(target, "rev-parse", "--is-inside-work-tree")
    if rc or inside.lower() != "true":
        return None, "Target is not a Git working tree"
    rc, branch = await _run_git_command(target, "rev-parse", "--abbrev-ref", "HEAD")
    if rc or not branch or branch in {"main", "master", "develop", "HEAD"}:
        return None, "Protected or detached branch cannot be pushed automatically"
    rc, head = await _run_git_command(target, "rev-parse", "HEAD")
    if rc or not head:
        return None, "Unable to resolve checkout HEAD"
    rc, status = await _run_git_command(target, "status", "--porcelain")
    if rc:
        return None, "Unable to inspect working tree status"
    if status:
        return None, "Working tree has uncommitted changes"
    return f"{target}@{branch}:{head}", None


@dataclass(frozen=True)
class _DirGitSnapshot:
    is_git: bool
    formatted: str = ""
    canonical_root: str | None = None
    toplevel: str = ""
    branch: str = ""
    head_sha: str = ""
    merge_base_sha: str = ""
    base_ref: str = ""
    changed_files_count: int = 0
    changed_lines_count: int = 0
    scope_label: str = ""
    incremental_summary: str = ""


def _parse_numstat(numstat_out: str) -> tuple[list[str], int, int]:
    """Parse ``git diff --numstat`` into formatted file entries plus total (+added, -deleted)."""
    entries: list[str] = []
    total_add = 0
    total_del = 0
    for raw_line in numstat_out.splitlines():
        parts = raw_line.split("\t", 2)
        if len(parts) != 3:
            continue
        add_raw, del_raw, filepath = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if not filepath:
            continue
        if add_raw == "-" or del_raw == "-":
            entries.append(f"{filepath} (binary)")
        else:
            add_n = int(add_raw) if add_raw.isdigit() else 0
            del_n = int(del_raw) if del_raw.isdigit() else 0
            total_add += add_n
            total_del += del_n
            entries.append(f"{filepath} (+{add_n}/-{del_n})")
    return entries, total_add, total_del


async def _collect_single_dir_git_snapshot(
    target_cwd: str,
    *,
    prior_head_sha: str | None = None,
) -> _DirGitSnapshot:
    """Collect verified Git toplevel, origin/*-first merge_base..HEAD SHA, and full file stats."""
    rc, inside = await _run_git_command(target_cwd, "rev-parse", "--is-inside-work-tree")
    if rc != 0 or inside.lower() != "true":
        return _DirGitSnapshot(is_git=False)

    rc_top, toplevel_raw = await _run_git_command(target_cwd, "rev-parse", "--show-toplevel")
    effective_root = toplevel_raw if (rc_top == 0 and toplevel_raw) else target_cwd
    try:
        effective_root = str(Path(effective_root).expanduser().resolve())
    except OSError:
        pass

    _, branch = await _run_git_command(effective_root, "rev-parse", "--abbrev-ref", "HEAD")
    _, head_sha = await _run_git_command(effective_root, "rev-parse", "HEAD")
    short_head = head_sha[:10] if head_sha else "unknown"
    _, status_out = await _run_git_command(effective_root, "status", "--short")
    _, wt_numstat = await _run_git_command(effective_root, "diff", "--numstat", "HEAD")

    canonical_root: str | None = None
    rc_common, common_dir = await _run_git_command(effective_root, "rev-parse", "--git-common-dir")
    if rc_common == 0 and common_dir:
        try:
            common_path = Path(effective_root, common_dir).resolve()
            canonical_root = str(common_path.parent if common_path.name == ".git" else common_path)
        except OSError:
            canonical_root = None

    merge_base_sha = ""
    matched_base_ref = ""
    branch_entries: list[str] = []
    branch_add = 0
    branch_del = 0
    branch_commits = ""

    if branch and branch not in _PROTECTED_BRANCHES:
        base_candidates: list[str] = []
        rc_sym, origin_head = await _run_git_command(
            effective_root, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"
        )
        if rc_sym == 0 and origin_head and origin_head != "origin":
            base_candidates.append(origin_head)
        for ref in ("origin/main", "origin/master", "origin/develop", "main", "master", "develop"):
            if ref not in base_candidates:
                base_candidates.append(ref)
        for base_ref in base_candidates:
            rc_mb, mb = await _run_git_command(effective_root, "merge-base", "HEAD", base_ref)
            if rc_mb == 0 and mb:
                merge_base_sha = mb
                matched_base_ref = base_ref
                _, branch_numstat = await _run_git_command(
                    effective_root, "diff", "--numstat", f"{merge_base_sha}..HEAD"
                )
                branch_entries, branch_add, branch_del = _parse_numstat(branch_numstat)
                _, branch_commits = await _run_git_command(
                    effective_root, "log", "--oneline", "-n", "15", f"{merge_base_sha}..HEAD"
                )
                break

    wt_entries, wt_add, wt_del = _parse_numstat(wt_numstat)
    untracked_files = [
        line[3:].strip()
        for line in (status_out.splitlines() if status_out else [])
        if line.startswith("?? ") and line[3:].strip()
    ]

    all_touched_paths: set[str] = set()
    for item in [*branch_entries, *wt_entries]:
        all_touched_paths.add(item.split(" (", 1)[0])
    all_touched_paths.update(untracked_files)
    total_files = len(all_touched_paths)
    total_lines = branch_add + branch_del + wt_add + wt_del

    status_lines = status_out.splitlines()[:80] if status_out else []
    status_block = "\n".join(status_lines) if status_lines else "(clean working tree)"
    lines = [
        f"- Directory: {effective_root} (branch: {branch or 'unknown'} @ {head_sha or 'unknown'})",
    ]
    if merge_base_sha and head_sha:
        lines.append(
            f"  merge_base ({matched_base_ref}): {merge_base_sha} -> HEAD: {head_sha} "
            f"(range: {merge_base_sha}..{head_sha})"
        )
    lines.append(f"  git status --short:\n{_indent_block(status_block, '    ')}")
    if branch_commits:
        lines.append(
            f"  commits in {merge_base_sha[:10]}..{short_head}:\n{_indent_block(branch_commits, '    ')}"
        )
    if branch_entries:
        file_block = "\n".join(branch_entries[:160])
        if len(branch_entries) > 160:
            file_block += f"\n... (+{len(branch_entries) - 160} more files; run git diff --stat {merge_base_sha}..HEAD)"
        lines.append(
            f"  committed branch diff ({len(branch_entries)} files, +{branch_add}/-{branch_del} lines vs {matched_base_ref}):\n"
            f"{_indent_block(file_block, '    ')}"
        )
    if wt_entries:
        wt_block = "\n".join(wt_entries[:120])
        if len(wt_entries) > 120:
            wt_block += f"\n... (+{len(wt_entries) - 120} more files; run git diff --stat HEAD)"
        lines.append(
            f"  uncommitted working-tree diff ({len(wt_entries)} files, +{wt_add}/-{wt_del} lines vs HEAD):\n"
            f"{_indent_block(wt_block, '    ')}"
        )

    if merge_base_sha and head_sha:
        scope_label = (
            f"{branch or 'HEAD'} ({merge_base_sha[:8]}..{head_sha[:8]}) · "
            f"{total_files} file{'s' if total_files != 1 else ''} (+{branch_add + wt_add}/-{branch_del + wt_del})"
        )
    else:
        scope_label = (
            f"{branch or 'HEAD'} @ {short_head} · "
            f"{total_files} changed file{'s' if total_files != 1 else ''} (+{wt_add}/-{wt_del})"
        )

    incremental_summary = ""
    if prior_head_sha and head_sha and prior_head_sha != head_sha:
        rc_inc, inc_numstat = await _run_git_command(
            effective_root, "diff", "--numstat", f"{prior_head_sha}..{head_sha}"
        )
        if rc_inc == 0:
            inc_entries, inc_add, inc_del = _parse_numstat(inc_numstat)
            _, inc_commits = await _run_git_command(
                effective_root, "log", "--oneline", "-n", "10", f"{prior_head_sha}..{head_sha}"
            )
            inc_parts = [
                f"Range: {prior_head_sha[:10]}..{head_sha[:10]} ({len(inc_entries)} files, +{inc_add}/-{inc_del} lines)"
            ]
            if inc_commits:
                inc_parts.append(f"New commits:\n{_indent_block(inc_commits, '  ')}")
            if inc_entries:
                inc_parts.append(
                    f"Incremental changed files:\n{_indent_block(chr(10).join(inc_entries[:80]), '  ')}"
                )
            incremental_summary = "\n".join(inc_parts)

    return _DirGitSnapshot(
        is_git=True,
        formatted="\n".join(lines),
        canonical_root=canonical_root,
        toplevel=effective_root,
        branch=branch,
        head_sha=head_sha,
        merge_base_sha=merge_base_sha,
        base_ref=matched_base_ref,
        changed_files_count=total_files,
        changed_lines_count=total_lines,
        scope_label=scope_label,
        incremental_summary=incremental_summary,
    )


def _indent_block(text: str, prefix: str) -> str:
    return "\n".join(f"{prefix}{line}" for line in text.splitlines())


def _read_bounded_review_md(target_dir: str) -> str:
    """Safely read up to 8 KiB from <target_dir>/REVIEW.md, rejecting symlinks/FIFOs outside root."""
    if not target_dir:
        return ""
    try:
        root_real = Path(target_dir).expanduser().resolve(strict=True)
        review_file = Path(target_dir).expanduser() / "REVIEW.md"
        if review_file.is_symlink():
            resolved_target = review_file.resolve(strict=True)
            if not resolved_target.is_relative_to(root_real):
                return ""
            open_path = resolved_target
        else:
            lstat_res = review_file.lstat()
            if not stat.S_ISREG(lstat_res.st_mode):
                return ""
            resolved_target = review_file.resolve(strict=True)
            if not resolved_target.is_relative_to(root_real):
                return ""
            open_path = review_file

        if not stat.S_ISREG(open_path.lstat().st_mode):
            return ""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(open_path), flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return ""
            with contextlib.suppress(OSError):
                os.set_blocking(fd, True)
            with os.fdopen(fd, "rb", closefd=False) as handle:
                raw_bytes = handle.read(_MAX_REVIEW_MD_BYTES)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
        return raw_bytes.decode("utf-8", errors="replace").strip()[:_MAX_REVIEW_MD_CHARS]
    except OSError:
        return ""


def _collect_workspace_memory_sync(
    candidate_paths: Sequence[str],
    *,
    objective: str,
    assistant_text: str,
) -> tuple[str | None, str, str]:
    """Match candidate paths against registered workspaces and read lessons + REVIEW.md off-loop."""
    workspace_id: str | None = None
    lessons_summary = ""
    review_md_excerpt = ""

    for path_str in candidate_paths:
        excerpt = _read_bounded_review_md(path_str)
        if excerpt:
            review_md_excerpt = excerpt
            break

    try:
        from ..workspace_manager import workspace_manager

        workspaces = list((getattr(workspace_manager, "workspaces", None) or {}).values())
        matched_ws = None
        best_len = -1
        resolved_candidates: list[Path] = []
        for raw_p in candidate_paths:
            if not raw_p:
                continue
            try:
                resolved_candidates.append(Path(raw_p).expanduser().resolve())
            except OSError:
                continue

        for ws in workspaces:
            ws_path_raw = getattr(ws, "path", None)
            if not ws_path_raw:
                continue
            try:
                ws_path = Path(ws_path_raw).expanduser().resolve()
            except OSError:
                continue
            for cand_path in resolved_candidates:
                if cand_path == ws_path or ws_path in cand_path.parents:
                    score = len(str(ws_path))
                    if score > best_len:
                        best_len = score
                        matched_ws = ws

        if matched_ws is not None:
            from ..feedback.common import (
                INLINE_LESSONS_MAX_COUNT,
                render_inline_lessons_block,
            )

            workspace_id = matched_ws.id
            query = f"{objective}\n{assistant_text[:1000]}"
            raw_items = workspace_manager._lesson_context_payload(matched_ws, query)
            feedback_store = None
            try:
                feedback_store = workspace_manager._feedback_store()
            except Exception:
                feedback_store = None

            enriched_items: list[dict[str, object]] = []
            matched_ids: list[str] = []
            for item in (raw_items or [])[:INLINE_LESSONS_MAX_COUNT]:
                if not isinstance(item, dict):
                    continue
                lid = str(item.get("id") or "").strip()
                if not lid:
                    continue
                enriched: dict[str, object] = dict(item)
                has_actionable = bool(
                    str(enriched.get("do") or "").strip()
                    or str(enriched.get("avoid") or "").strip()
                    or str(enriched.get("summary") or "").strip()
                )
                if feedback_store is not None and not has_actionable:
                    try:
                        full = feedback_store.get_lesson(matched_ws.id, lid)
                        enriched["title"] = enriched.get("title") or getattr(full, "title", "")
                        enriched["summary"] = getattr(full, "summary", "") or ""
                        enriched["applies_when"] = list(getattr(full, "applies_when", []) or [])
                        enriched["do"] = getattr(full, "do", "") or ""
                        enriched["avoid"] = getattr(full, "avoid", "") or ""
                    except Exception:
                        pass
                enriched_items.append(enriched)
                matched_ids.append(lid)

            if enriched_items:
                lessons_summary = render_inline_lessons_block(
                    enriched_items,
                    workspace_id=matched_ws.id,
                    role="strict_review",
                    max_chars=_MAX_LESSONS_CHARS,
                    max_items=INLINE_LESSONS_MAX_COUNT,
                )
                if feedback_store is not None and matched_ids:
                    dedupe_digest = hashlib.sha256(objective.encode("utf-8")).hexdigest()[:16]
                    try:
                        feedback_store.record_lesson_hit(
                            matched_ws.id,
                            matched_ids,
                            task_id=f"strict-review:{dedupe_digest}",
                        )
                    except Exception:
                        pass
    except Exception:
        logger.debug("Skipping workspace lesson lookup during Goal strict review", exc_info=True)

    return workspace_id, lessons_summary, review_md_excerpt


async def collect_strict_review_context(
    cwd: str | None,
    *,
    objective: str,
    assistant_text: str,
    checkpoint: GoalCheckpoint | None = None,
    tab_id: str | None = None,
    prior_reviewed_head_sha: str | None = None,
) -> StrictReviewContext:
    """Gather objective situational facts (Git diff/status, Workspace lessons, REVIEW.md, parent facts)."""
    effective_cwd = (cwd or "").strip()
    tab_facts = await asyncio.to_thread(_collect_parent_tab_facts_sync, tab_id, objective=objective)
    probes, cwd_dirs, resolved_cwd = await asyncio.to_thread(
        _detect_referenced_worktrees_sync,
        effective_cwd,
        objective=objective,
        assistant_text=assistant_text,
        checkpoint=checkpoint,
        extra_mentions=tab_facts.worktree_mentions,
    )
    referenced = await _verify_worktree_probes(
        probes,
        resolved_cwd,
        include_cwd=False,
        allow_unverified_for_push_guard=False,
    )

    cwd_toplevel = ""
    cwd_branch = ""
    if effective_cwd:
        rc_top, top_out = await _run_git_command(effective_cwd, "rev-parse", "--show-toplevel")
        if rc_top == 0 and top_out:
            try:
                cwd_toplevel = str(Path(top_out).expanduser().resolve())
            except OSError:
                cwd_toplevel = top_out
            _, cwd_branch = await _run_git_command(
                cwd_toplevel, "rev-parse", "--abbrev-ref", "HEAD"
            )

    # When tab.cwd is a container directory (not a Git repo) or sits on a protected primary branch,
    # inspect the parent Tab's recent tool directories to locate the real active Git repo/worktree.
    if (
        not referenced
        and tab_facts.recent_activity_dirs
        and (not cwd_toplevel or cwd_branch in _PROTECTED_BRANCHES)
    ):
        recent_tops = await _resolve_recent_git_toplevels(
            tab_facts.recent_activity_dirs, base_cwd=effective_cwd
        )
        for top in recent_tops:
            if top != cwd_toplevel and top not in referenced:
                referenced.append(top)

    primary_cwd = referenced[0] if referenced else (cwd_toplevel or effective_cwd)

    inspect_dirs: list[str] = []
    for d in [*referenced, *([cwd_toplevel] if cwd_toplevel else cwd_dirs)]:
        if d and d not in inspect_dirs:
            inspect_dirs.append(d)

    any_git = False
    git_blocks: list[str] = []
    canonical_roots: list[str] = []
    primary_snapshot: _DirGitSnapshot | None = None
    total_diff_files = 0
    total_diff_lines = 0

    for d in inspect_dirs:
        snap = await _collect_single_dir_git_snapshot(
            d,
            prior_head_sha=prior_reviewed_head_sha if primary_snapshot is None else None,
        )
        if snap.is_git:
            any_git = True
            git_blocks.append(snap.formatted)
            if primary_snapshot is None:
                primary_snapshot = snap
            total_diff_files += snap.changed_files_count
            total_diff_lines += snap.changed_lines_count
            if snap.canonical_root and snap.canonical_root not in canonical_roots:
                canonical_roots.append(snap.canonical_root)

    if any_git:
        git_summary = "\n".join(git_blocks)[:_MAX_GIT_SUMMARY_CHARS]
    else:
        git_summary = (
            "Target directory is not a Git repository; verify files, outputs, "
            "and evidence directly against the Objective."
        )

    all_candidate_paths = [
        p for p in [*referenced, primary_cwd, effective_cwd, *canonical_roots] if p
    ]
    workspace_id, lessons_summary, review_md_excerpt = await asyncio.to_thread(
        _collect_workspace_memory_sync,
        all_candidate_paths,
        objective=objective,
        assistant_text=assistant_text,
    )

    reviewed_scope = (
        primary_snapshot.scope_label
        if primary_snapshot is not None
        else (Path(primary_cwd).name if primary_cwd else "")
    )
    reviewed_head_sha = primary_snapshot.head_sha if primary_snapshot is not None else ""
    incremental_diff_summary = (
        primary_snapshot.incremental_summary if primary_snapshot is not None else ""
    )

    return StrictReviewContext(
        primary_cwd=primary_cwd,
        referenced_worktrees=referenced,
        is_git_repo=any_git,
        git_summary=git_summary,
        workspace_id=workspace_id,
        lessons_summary=lessons_summary,
        review_md_excerpt=review_md_excerpt,
        user_intent_summary=tab_facts.user_intent_summary,
        verification_commands_summary=tab_facts.verification_commands_summary,
        incremental_diff_summary=incremental_diff_summary,
        reviewed_scope=reviewed_scope,
        reviewed_head_sha=reviewed_head_sha,
        diff_files_count=total_diff_files,
        diff_lines_count=total_diff_lines,
    )
