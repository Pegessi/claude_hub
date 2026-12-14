"""Bounded progress summary for a subagent turn that never returned an answer.

A subagent turn that hits its time budget is cancelled by the provider adapter,
so the caller receives no final text. The full history still exists: the
subagent's Chat owns a durable structured stream, and its working directory is a
real checkout. This module turns those two read-only sources into a short,
bounded summary so the caller knows what was finished, what was in flight, and
where the work stands, instead of re-mining logs and git by hand.

Everything here is best effort and strictly bounded:

- the stream read is capped by an event budget and an overall deadline;
- the git probe runs with a single wall-clock budget and skips any directory
  that is missing, unreadable, or not a git checkout;
- every rendered field and the final text are capped.

Nothing here writes to the repository, the stream, or the subagent record.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import subprocess
import time
from typing import Any, Awaitable, Callable, Iterable, List, Optional, Sequence, Tuple

from ..models.agent_stream import AgentStreamEvent, AgentStreamEventType
from ..models.subagent import (
    SUBAGENT_SALVAGE_ERROR_MAX_CHARS,
    SUBAGENT_SALVAGE_MAX_INFLIGHT,
    SUBAGENT_SALVAGE_MAX_STEPS,
    Subagent,
    SubagentSalvageDigest,
    SubagentSalvageGitState,
    SubagentSalvageToolStep,
    SubagentTurn,
    subagent_resume_hint,
)

logger = logging.getLogger(__name__)

SalvageCollector = Callable[[Any, Any, Tuple[str, ...]], Awaitable[SubagentSalvageDigest]]
"""``collect_salvage(record, turn, stream_turn_ids) -> bounded digest``."""

# Per-field caps. A timeout report must stay readable in a parent wakeup and
# in a terminal, so nothing here is proportional to the size of the turn.
MAX_TOOL_NAME_CHARS = 48
MAX_TOOL_TARGET_CHARS = 120
MAX_TOOL_PREVIEW_CHARS = 160
MAX_ASSISTANT_TEXT_CHARS = 1_200
MAX_THINKING_TEXT_CHARS = 400
MAX_ERROR_CHARS = 200
MAX_PATH_CHARS = 160
MAX_BRANCH_CHARS = 120
MAX_COMMIT_CHARS = 160
MAX_MAX_DIRTY_FILES = 15

# Stream reads are local SQLite scans; the event budget and the deadline keep a
# enormous or slow store from delaying the caller's timeout report.
MAX_EVENTS = 4_000
STREAM_TIMEOUT_SECONDS = 2.0

# One total budget across every git command the probe runs.
GIT_BUDGET_SECONDS = 0.5
GIT_STATUS_TIMEOUT_SECONDS = 0.3


def _clip(text: str, limit: int) -> str:
    collapsed = " ".join(str(text).split())
    if collapsed and len(collapsed) > limit:
        return collapsed[: max(1, limit - 1)].rstrip() + "…"
    if not collapsed and len(str(text)) > limit:
        return str(text)[:limit]
    return collapsed


def _payload_text(payload: dict) -> str:
    """Best-effort one-line excerpt of a provider-specific payload value."""
    for key in ("result", "output", "stdout", "summary", "text", "message", "input", "args"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, dict):
            for inner in ("command", "path", "file_path", "prompt", "pattern", "query", "cmd"):
                candidate = value.get(inner)
                if isinstance(candidate, str) and candidate.strip():
                    return candidate
            pieces = [
                f"{key}={value}"
                for key, value in list(value.items())[:3]
                if isinstance(value, str) and value.strip()
            ]
            if pieces:
                return ", ".join(pieces)
    return ""


def _rolling(chunks: Tuple[str, ...], chunk: str, limit: int, keep: int = 40) -> Tuple[str, ...]:
    """Keep the tail of a possibly long stream without unbounded growth."""
    if not chunk:
        return chunks
    kept = (chunks + (chunk,))[-keep:]
    while len("".join(kept)) > limit and len(kept) > 1:
        kept = kept[1:]
    return kept


def _tail(chunks: Sequence[str], limit: int) -> Optional[str]:
    text = "".join(chunks)[-limit:]
    clipped = _clip(text, limit)
    return clipped or None


def build_salvage_digest(events: Iterable[AgentStreamEvent]) -> SubagentSalvageDigest:
    """Summarize a turn's structured events. Pure and bounded; never raises."""
    tool_calls = 0
    tool_failures = 0
    recent: List[SubagentSalvageToolStep] = []
    pending: dict[str, SubagentSalvageToolStep] = {}
    text_chunks: Tuple[str, ...] = ()
    thinking_chunks: Tuple[str, ...] = ()
    last_error = ""
    scanned = 0
    for event in events:
        scanned += 1
        if scanned > MAX_EVENTS:
            break
        payload = event.payload if isinstance(event.payload, dict) else {}
        if event.type == AgentStreamEventType.TOOL_CALL_STARTED:
            tool_calls += 1
            step = SubagentSalvageToolStep(
                name=_clip(str(payload.get("name") or "tool"), MAX_TOOL_NAME_CHARS),
                target=_clip(_payload_text(payload), MAX_TOOL_TARGET_CHARS),
                status="running",
            )
            call_id = payload.get("tool_call_id")
            if isinstance(call_id, str) and call_id:
                pending[call_id] = step
            else:
                recent.append(step)
        elif event.type == AgentStreamEventType.TOOL_CALL_COMPLETED:
            call_id = payload.get("tool_call_id")
            started = pending.pop(call_id, None) if isinstance(call_id, str) else None
            raw_status = str(payload.get("status") or "completed")
            failed = raw_status in {"failed", "declined", "error", "cancelled"}
            if failed:
                tool_failures += 1
            recent.append(
                SubagentSalvageToolStep(
                    name=_clip(
                        str(payload.get("name") or (started.name if started else "tool")),
                        MAX_TOOL_NAME_CHARS,
                    ),
                    target=_clip(
                        _payload_text(payload) or (started.target if started is not None else ""),
                        MAX_TOOL_TARGET_CHARS,
                    ),
                    status="failed" if failed else "completed",
                    preview=_clip(
                        str(payload.get("result") or payload.get("output") or ""),
                        MAX_TOOL_PREVIEW_CHARS,
                    ),
                )
            )
        elif event.type == AgentStreamEventType.TEXT_DELTA:
            chunk = payload.get("text")
            if isinstance(chunk, str):
                text_chunks = _rolling(text_chunks, chunk, MAX_ASSISTANT_TEXT_CHARS)
        elif event.type == AgentStreamEventType.THINKING_DELTA:
            chunk = payload.get("text")
            if isinstance(chunk, str):
                thinking_chunks = _rolling(thinking_chunks, chunk, MAX_THINKING_TEXT_CHARS)
        elif event.type == AgentStreamEventType.ERROR:
            message = payload.get("message")
            if isinstance(message, str) and message.strip():
                last_error = _clip(message, MAX_ERROR_CHARS)
    return SubagentSalvageDigest(
        stream_events_read=min(scanned, MAX_EVENTS),
        tool_calls_total=tool_calls,
        tool_calls_failed=tool_failures,
        inflight_tools=list(pending.values())[-SUBAGENT_SALVAGE_MAX_INFLIGHT:],
        recent_tools=recent[-SUBAGENT_SALVAGE_MAX_STEPS:],
        last_assistant_text=_tail(text_chunks, MAX_ASSISTANT_TEXT_CHARS),
        last_thinking_text=_tail(thinking_chunks, MAX_THINKING_TEXT_CHARS),
        notes=[f"Last stream error: {last_error}"] if last_error else [],
    )


def _run_git(cwd: str, args: Sequence[str], timeout: float) -> Optional[str]:
    if timeout <= 0:
        return None
    try:
        completed = subprocess.run(
            ["git", "--no-optional-locks", "-C", cwd, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={
                "PATH": os.environ.get("PATH", ""),
                "LC_ALL": "C",
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_PAGER": "cat",
            },
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def parse_workspace_porcelain(output: str) -> SubagentSalvageGitState:
    """Parse ``git status --porcelain=v1 -b`` output into a bounded snapshot."""
    branch: Optional[str] = None
    detached = False
    dirty_files: List[str] = []
    dirty_count = 0
    untracked = 0
    for line in output.splitlines():
        if not line.strip():
            continue
        if line.startswith("## "):
            head = line[3:].strip()
            if head.startswith("No commits yet on "):
                branch = _clip(head.removeprefix("No commits yet on "), MAX_BRANCH_CHARS)
            elif "no branch" in head or head.startswith("HEAD ("):
                detached = True
                branch = None
            else:
                branch = _clip(head.split("...", 1)[0].split(" ", 1)[0], MAX_BRANCH_CHARS)
            continue
        status = line[:2]
        path = line[3:].strip() if len(line) > 3 else ""
        if not path:
            continue
        if status == "??":
            untracked += 1
            continue
        dirty_count += 1
        if len(dirty_files) < MAX_MAX_DIRTY_FILES:
            entry = f"{status.strip()} {path}" if status.strip() else path
            dirty_files.append(_clip(entry, MAX_PATH_CHARS))
    return SubagentSalvageGitState(
        branch=branch,
        detached=detached,
        dirty_count=dirty_count,
        dirty_files=dirty_files,
        untracked_count=untracked,
    )


def probe_workspace(
    cwd: Optional[str], *, budget_seconds: float = GIT_BUDGET_SECONDS
) -> Optional[SubagentSalvageGitState]:
    """Read-only git snapshot of ``cwd`` within one total wall-clock budget.

    Missing directories, non-git checkouts and slow git installations all skip
    gracefully (``None``), so a timeout report is never delayed or failed by it.
    """
    if not cwd or not os.path.isdir(cwd):
        return None
    started = time.monotonic()
    status_out = _run_git(
        cwd,
        ["status", "--porcelain=v1", "-b", "--untracked-files=normal"],
        min(budget_seconds, GIT_STATUS_TIMEOUT_SECONDS),
    )
    if status_out is None:
        return None
    remaining = budget_seconds - (time.monotonic() - started)
    log_out = _run_git(cwd, ["log", "-1", "--format=%h%x20%s"], remaining)
    state = parse_workspace_porcelain(status_out)
    if log_out and log_out.strip():
        return state.model_copy(update={"head_commit": _clip(log_out.strip(), MAX_COMMIT_CHARS)})
    return state


def render_salvage(digest: SubagentSalvageDigest) -> str:
    """Render a digest as short, self-explanatory plain text."""
    budget = ""
    if digest.effective_timeout_seconds:
        budget = f"Budget: {_seconds(digest.effective_timeout_seconds)} per turn"
        if digest.initial_timeout_seconds and (
            digest.effective_timeout_seconds > digest.initial_timeout_seconds + 0.5
        ):
            budget += (
                f" (started at {_seconds(digest.initial_timeout_seconds)},"
                f" renewed {digest.renewal_count}x while active)"
            )
        if digest.wind_down_issued:
            budget += "; the model was asked to wrap up before the deadline"
        budget += f"; elapsed {_seconds(digest.elapsed_seconds)}."
    lines = ["Progress recovered at timeout:"]
    if budget:
        lines.append(f"- {budget}")
    lines.append(
        f"- Activity: {digest.tool_calls_total} tool call(s)"
        + (f", {digest.tool_calls_failed} failed" if digest.tool_calls_failed else "")
        + f", {digest.stream_events_read} stream event(s) read"
    )
    if digest.inflight_tools:
        lines.append("- In flight at timeout:")
        for step in digest.inflight_tools:
            lines.append(f"  - {_render_step(step)}")
    if digest.recent_tools:
        lines.append("- Recent completed tools:")
        for step in digest.recent_tools:
            lines.append(f"  - {_render_step(step)}")
    if digest.last_assistant_text:
        lines.append(f'- Last assistant text: "{digest.last_assistant_text}"')
    if digest.last_thinking_text:
        lines.append(f'- Last reasoning text: "{digest.last_thinking_text}"')
    git_state = digest.git_state
    if git_state is not None:
        where = "detached HEAD" if git_state.detached else (git_state.branch or "unknown branch")
        head = f", HEAD {git_state.head_commit}" if git_state.head_commit else ""
        lines.append(f"- Working directory: {where}{head}")
        if git_state.dirty_count or git_state.untracked_count:
            parts = []
            if git_state.dirty_count:
                parts.append(f"{git_state.dirty_count} changed")
            if git_state.untracked_count:
                parts.append(f"{git_state.untracked_count} untracked")
            summary = ", ".join(parts)
            if git_state.dirty_files:
                summary += ": " + ", ".join(git_state.dirty_files)
                hidden = git_state.dirty_count - len(git_state.dirty_files)
                if hidden > 0:
                    summary += f" (+{hidden} more)"
            lines.append(f"- Uncommitted work: {summary}")
        else:
            lines.append("- Uncommitted work: none (working tree clean)")
    for note in digest.notes:
        lines.append(f"- {note}")
    return "\n".join(lines)


def _render_step(step: SubagentSalvageToolStep) -> str:
    text = step.name
    if step.target:
        text += f" ({step.target})"
    text += f" [{step.status}]"
    if step.preview:
        text += f": {step.preview}"
    return text


def _seconds(value: float) -> str:
    # A budget is always shown as at least one second, never "0s".
    total = max(1, int(math.ceil(value))) if value > 0 else 0
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m" if minutes else f"{hours}h"
    if minutes and seconds:
        return f"{minutes}m{seconds:02d}s"
    if minutes:
        return f"{minutes}m"
    return f"{seconds}s"


def format_timeout_error(record: Subagent, turn: SubagentTurn) -> str:
    """Turn-level error text for a timed-out turn, carrying the salvage digest."""
    effective = turn.timeout_seconds
    initial = turn.initial_timeout_seconds or effective
    budget = f"No final answer within {_seconds(int(effective))}"
    if initial and effective > initial + 0.5:
        budget += (
            f" (started at {_seconds(int(initial))}, renewed {turn.renewal_count}x "
            "while the turn was active)"
        )
    budget += "; the turn was cancelled."
    parts = [budget]
    if turn.salvage is not None:
        parts.append(render_salvage(turn.salvage))
    hint = subagent_resume_hint(record, turn)
    if hint:
        parts.append(hint)
    text = "\n".join(part for part in parts if part)
    if len(text) <= SUBAGENT_SALVAGE_ERROR_MAX_CHARS:
        return text
    return text[: SUBAGENT_SALVAGE_ERROR_MAX_CHARS - 1].rstrip() + "…"


async def read_turn_events(store: object, turn_ids: Sequence[str]) -> List[AgentStreamEvent]:
    """Read the bounded event tail of one or more stream turns."""
    iterator = getattr(store, "iter_events", None)
    if not callable(iterator):
        return []
    collected: List[AgentStreamEvent] = []
    budget = MAX_EVENTS
    failures = 0
    for turn_id in turn_ids:
        if not turn_id or budget <= 0:
            continue

        def read_turn(tid: str = turn_id) -> List[AgentStreamEvent]:
            return list(iterator(turn_id=tid))

        try:
            events = await asyncio.to_thread(read_turn)
        except Exception:
            failures += 1
            logger.debug("Salvage could not read stream turn %s", turn_id, exc_info=True)
            continue
        if len(events) > budget:
            events = events[-budget:]
        budget -= len(events)
        collected.extend(events)
    if failures and not collected:
        # Every read failed: report it once so the digest explains the gap.
        raise RuntimeError("no readable stream turn")
    return collected


async def collect_salvage(
    *,
    store: Optional[object],
    turn_ids: Sequence[str],
    cwd: Optional[str],
    stream_timeout_seconds: float = STREAM_TIMEOUT_SECONDS,
    git_budget_seconds: float = GIT_BUDGET_SECONDS,
) -> SubagentSalvageDigest:
    """Read both sources and return a bounded digest (possibly mostly empty)."""
    notes: List[str] = []
    events: List[AgentStreamEvent] = []
    if store is None:
        notes.append("The subagent's Chat stream was not readable.")
    else:
        try:
            events = await asyncio.wait_for(
                read_turn_events(store, turn_ids), timeout=stream_timeout_seconds
            )
        except asyncio.TimeoutError:
            notes.append("Reading the Chat stream took too long and was skipped.")
        except Exception:
            logger.debug("Salvage stream read failed", exc_info=True)
            notes.append("The subagent's Chat stream could not be read.")
    digest = build_salvage_digest(events)
    workspace: Optional[SubagentSalvageGitState] = None
    try:
        workspace = await asyncio.wait_for(
            asyncio.to_thread(probe_workspace, cwd, budget_seconds=git_budget_seconds),
            timeout=git_budget_seconds + 0.25,
        )
    except asyncio.TimeoutError:
        notes.append("The working directory check exceeded its 0.5s budget and was skipped.")
    except Exception:
        workspace = None
    if workspace is None and cwd and os.path.isdir(cwd):
        notes.append("Working directory git state was not readable (not a git checkout).")
    return digest.model_copy(
        update={
            "git_state": workspace,
            "notes": [*(digest.notes), *notes],
        }
    )


async def collect_turn_salvage(
    collector: Optional[SalvageCollector],
    record: Subagent,
    turn: SubagentTurn,
) -> SubagentSalvageDigest:
    """Recover what a timed-out turn had done, with the budget it started with.

    Best effort and never raises: a failed collector still yields the budget
    facts so the caller learns why the turn ended.
    """
    from ..models.subagent import utc_now

    turn_ids = (turn.turn_id,)
    if collector is None:
        digest = SubagentSalvageDigest(
            notes=["Progress could not be recovered from the Chat stream."]
        )
    else:
        try:
            digest = await collector(record, turn, turn_ids)
        except Exception:
            logger.exception("Salvage collection failed for subagent turn %s", turn.turn_id)
            digest = SubagentSalvageDigest(
                notes=["Progress could not be recovered from the Chat stream."]
            )
    return digest.model_copy(
        update={
            "initial_timeout_seconds": turn.initial_timeout_seconds,
            "effective_timeout_seconds": turn.timeout_seconds,
            "renewal_count": turn.renewal_count,
            "wind_down_issued": turn.wind_down_issued,
            "elapsed_seconds": max(
                0.0,
                ((turn.completed_at or utc_now()) - turn.started_at).total_seconds(),
            ),
        }
    )
