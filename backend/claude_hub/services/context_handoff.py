"""Deterministic, zero-LLM main-chat context handoff and compact history digest.

Combines Claude Hub's ``Copy Link`` deep-link convention with a ``<0.2s``
deterministic workspace/turn snapshot and a compact multi-turn SQLite history
digest (``claude-hub tab history <tab_id>`` / ``GET /api/tabs/{id}/history`` /
``GET /api/workspaces/tabs/{id}/stream/digest``):

1. **Zero external LLM calls (``<0.2s`` instant handoff)**:
   - Upgraded ``Copy Link`` deep-link header pointing to ``claude-hub tab history``
     and the compact digest endpoint (with raw ``/stream/events`` as fallback)
   - Turn 1 original user goal + recent 2~3 turns snapshot
   - Live lock-free ``cwd`` git branch/dirty status & ``git diff --stat``
   - Still-running Hub subagents linked to the source tab
   - Actionable closing instruction to run ``claude-hub tab history <source_tab_id>``
2. **Compact multi-turn history digest (``<= 12 KiB``, ``mask_secrets`` redacted)**:
   - Latest historical compaction summary block (when present in stream/sidecar)
   - All turns' ``turn_started`` + ``turn_completed`` (``assistant_text``) without
     intermediate multi-megabyte tool output noise, plus recently edited files
   - On-demand deep dive via ``?turn=<N>`` (full Q&A + key tool summaries for turn N)
     or ``?search=<keyword>`` (case-insensitive turn filtering across Q&A).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)
from urllib.parse import quote

from ..models.agent_stream import AgentStreamEvent, AgentStreamEventType
from ..models.subagent import SubagentSalvageGitState, SubagentTurnStatus
from .agent_stream.redaction import mask_secrets
from .local_storage import read_document, unpack, write_document
from .runtime_isolation import resolve_runtime_home
from .subagent_salvage import probe_workspace

logger = logging.getLogger(__name__)

HANDOFF_MAX_BYTES = 12 * 1024
DIGEST_MAX_BYTES = 12 * 1024
SKELETON_GIT_BUDGET_SECONDS = 0.12
SKELETON_DIFF_STAT_TIMEOUT_SECONDS = 0.06
SKELETON_STREAM_TIMEOUT_SECONDS = 0.12
MAX_FIRST_GOAL_CHARS = 600
MAX_TURN_USER_CHARS = 500
MAX_TURN_ASSISTANT_CHARS = 800
MAX_DIFF_STAT_CHARS = 1500
MAX_RECENT_TURNS = 3
MAX_STORED_HANDOFF_LINKS = 1000

DIGEST_OVERVIEW_USER_CHARS = 320
DIGEST_OVERVIEW_ASSISTANT_CHARS = 480
DIGEST_TURN_USER_CHARS = 4000
DIGEST_TURN_ASSISTANT_CHARS = 5000
DIGEST_SEARCH_USER_CHARS = 600
DIGEST_SEARCH_ASSISTANT_CHARS = 900
DIGEST_COMPACTION_SUMMARY_CHARS = 1800
DIGEST_MAX_TOOL_SUMMARIES = 30
DIGEST_TOOL_ARGS_CHARS = 120
DIGEST_TOOL_RESULT_CHARS = 180

SummaryMode = Literal["deterministic"]
DigestMode = Literal["overview", "turn", "search"]

_WRITE_TOOLS = frozenset(
    {
        "edit",
        "edit_file",
        "write",
        "write_file",
        "write_to_file",
        "apply_patch",
        "multi_edit",
        "multiedit",
        "replace_file_content",
        "multi_replace_file_content",
        "strreplace",
        "notebookedit",
    }
)
_CONTINUATION_SUFFIX_RE = re.compile(r"\s*\(续(?:\s+(\d+))?\)\s*$")
_SUMMARY_TAG_RE = re.compile(r"<summary>\s*([\s\S]*?)\s*</summary>", re.IGNORECASE)


@dataclass(frozen=True)
class TurnExcerpt:
    """Compact summary of one completed or active conversation turn."""

    turn_id: str
    user_text: str
    assistant_text: str


@dataclass(frozen=True)
class ActiveSubagentBrief:
    """Running child subagent attached to the source tab."""

    subagent_id: str
    name: str
    status: str
    turn_id: Optional[str] = None
    tab_id: Optional[str] = None


@dataclass(frozen=True)
class HandoffSkeleton:
    """Deterministic facts extracted in <0.2s with zero LLM tokens."""

    source_tab_id: str
    source_tab_name: str
    cwd: Optional[str] = None
    first_goal: str = ""
    recent_turns: Tuple[TurnExcerpt, ...] = ()
    edited_files: Tuple[str, ...] = ()
    git_state: Optional[SubagentSalvageGitState] = None
    git_diff_stat: Optional[str] = None
    running_subagents: Tuple[ActiveSubagentBrief, ...] = ()
    extra_instruction: Optional[str] = None


@dataclass(frozen=True)
class HandoffPackage:
    """Final redacted, size-capped handoff draft ready to pre-fill a new tab composer."""

    source_tab_id: str
    draft_text: str
    summary_mode: SummaryMode
    elapsed_ms: int
    draft_bytes: int
    skeleton: HandoffSkeleton


@dataclass(frozen=True)
class TabTurnDigest:
    """One turn in a compact multi-turn conversation history digest."""

    turn_number: int
    turn_id: str
    user_text: str
    assistant_text: str
    tool_summaries: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "turn_number": self.turn_number,
            "turn_id": self.turn_id,
            "user_text": self.user_text,
            "assistant_text": self.assistant_text,
            "tool_summaries": list(self.tool_summaries),
        }


@dataclass(frozen=True)
class TabHistoryDigest:
    """Bounded, secret-redacted multi-turn digest for ``claude-hub tab history``."""

    tab_id: str
    tab_name: str
    workspace_id: str
    stream_session_id: str
    mode: DigestMode
    total_turns: int
    matched_turns: int
    turn_filter: Optional[int] = None
    search_query: Optional[str] = None
    compaction_summary: Optional[str] = None
    turns: Tuple[TabTurnDigest, ...] = ()
    edited_files: Tuple[str, ...] = ()
    markdown: str = ""
    digest_bytes: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tab_id": self.tab_id,
            "tab_name": self.tab_name,
            "workspace_id": self.workspace_id,
            "stream_session_id": self.stream_session_id,
            "mode": self.mode,
            "total_turns": self.total_turns,
            "matched_turns": self.matched_turns,
            "turn_filter": self.turn_filter,
            "search_query": self.search_query,
            "compaction_summary": self.compaction_summary,
            "turns": [t.to_dict() for t in self.turns],
            "edited_files": list(self.edited_files),
            "markdown": self.markdown,
            "digest_bytes": self.digest_bytes,
        }


def handoff_tab_name(source_name: str) -> str:
    """Derive a clean continuation tab title without stacking ``(续) (续)``."""
    base = (source_name or "Chat").strip() or "Chat"
    match = _CONTINUATION_SUFFIX_RE.search(base)
    if not match:
        return f"{base} (续)"
    prefix = base[: match.start()].rstrip() or "Chat"
    prev_num = int(match.group(1)) if match.group(1) else 1
    return f"{prefix} (续 {prev_num + 1})"


def build_tab_share_text(
    tab_id: str,
    *,
    origin: str = "http://localhost:8173",
    pathname: str = "/",
) -> str:
    """Build the same Copy Link share text produced by frontend ``deepLink.ts``."""
    clean_origin = (origin or "http://localhost:8173").rstrip("/")
    clean_path = pathname if pathname.startswith("/") else f"/{pathname}"
    encoded_id = quote(tab_id, safe="")
    link = f"{clean_origin}{clean_path}?tab={encoded_id}"
    digest_url = f"{clean_origin}/api/workspaces/tabs/{encoded_id}/stream/digest"
    events_url = (
        f"{clean_origin}/api/workspaces/tabs/{encoded_id}/stream/events"
        "?since_sequence=-1&limit=5000"
    )
    return "\n".join(
        [
            link,
            "",
            "Claude Hub deep link. To read this conversation (compact multi-turn digest first):",
            f'  CLI: claude-hub tab history {tab_id}  (deep dive: --turn <N> or --search "<keyword>")',
            f"  API: {digest_url}  (or /api/tabs/{encoded_id}/history; supports ?turn=<N>&search=<keyword>)",
            "Low-level raw stream fallback (authenticated GET; returns paged JSON — follow next_sequence until has_more=false):",
            f"  {events_url}",
        ]
    )


def handoff_closing_instruction(source_tab_id: str) -> str:
    """Return the standard closing instruction appended to a handoff draft."""
    return (
        f"请先运行 `claude-hub tab history {source_tab_id}` 熟悉原会话完整脉络"
        "（如需细节可用 `--search` / `--turn`），再接着往下推进："
    )


def _clip(text: str, limit: int) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(1, limit - 1)].rstrip() + "…"


def _clip_around_keyword(text: str, keyword: str, limit: int) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit or not keyword:
        return collapsed
    idx = collapsed.lower().find(keyword.lower())
    if idx < 0 or idx + len(keyword) < limit:
        return _clip(collapsed, limit)
    half = max(20, (limit - len(keyword)) // 2)
    start = max(0, idx - half)
    end = min(len(collapsed), start + limit - 2)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(collapsed) else ""
    return f"{prefix}{collapsed[start:end].strip()}{suffix}"


def _truncate_utf8_bytes(
    text: str,
    max_bytes: int,
    *,
    preserve_tail: Optional[str] = None,
) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    tail_block = f"\n\n{preserve_tail.strip()}" if preserve_tail and preserve_tail.strip() else ""
    notice = "\n\n[... 已按 12KB 上限自动裁剪，原会话仍完整保留]"
    reserved = (notice + tail_block).encode("utf-8")
    budget = max(0, max_bytes - len(reserved))
    clipped = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
    return clipped + notice + tail_block


def _run_git_diff_stat(cwd: Optional[str], *, timeout: float) -> Optional[str]:
    if not cwd or timeout <= 0 or not os.path.isdir(cwd):
        return None
    try:
        completed = subprocess.run(
            ["git", "--no-optional-locks", "-C", cwd, "diff", "--stat", "--no-color"],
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
    out = completed.stdout.strip()
    if not out:
        return None
    if len(out) > MAX_DIFF_STAT_CHARS:
        lines = out.splitlines()
        kept: List[str] = []
        total = 0
        for line in lines:
            if total + len(line) + 1 > MAX_DIFF_STAT_CHARS - 32:
                kept.append("… (diff --stat truncated)")
                break
            kept.append(line)
            total += len(line) + 1
        return "\n".join(kept)
    return out


def _probe_git_snapshot(
    cwd: Optional[str], *, budget_seconds: float = SKELETON_GIT_BUDGET_SECONDS
) -> Tuple[Optional[SubagentSalvageGitState], Optional[str]]:
    if not cwd or not os.path.isdir(cwd):
        return (None, None)
    started = time.monotonic()
    git_state = probe_workspace(cwd, budget_seconds=min(0.08, budget_seconds))
    if git_state is None:
        return (None, None)
    remaining = max(0.0, budget_seconds - (time.monotonic() - started))
    diff_stat = _run_git_diff_stat(cwd, timeout=min(SKELETON_DIFF_STAT_TIMEOUT_SECONDS, remaining))
    return (git_state, diff_stat)


def _extract_edited_file_from_tool_payload(
    payload: Mapping[str, Any],
    seen_files: set[str],
    edited_files: List[str],
) -> None:
    name = str(payload.get("name") or "").strip().lower()
    if ":" in name:
        name = name.rsplit(":", 1)[-1]
    if name not in _WRITE_TOOLS:
        return
    args = payload.get("args") or payload.get("input") or {}
    if isinstance(args, Mapping):
        for key in ("file_path", "path", "AbsolutePath", "TargetFile", "filename"):
            val = args.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in seen_files:
                seen_files.add(val.strip())
                edited_files.append(val.strip())
                break


def extract_turns_from_events(
    head_events: Sequence[AgentStreamEvent],
    tail_events: Sequence[AgentStreamEvent],
) -> Tuple[str, Tuple[TurnExcerpt, ...], Tuple[str, ...]]:
    """Extract ``(first_goal, recent_turns, edited_files)`` from stream pages."""
    first_goal = ""
    for ev in head_events:
        if ev.type == AgentStreamEventType.TURN_STARTED and isinstance(ev.payload, Mapping):
            summary = ev.payload.get("summary") or ev.payload.get("text")
            if isinstance(summary, str) and summary.strip():
                first_goal = _clip(summary, MAX_FIRST_GOAL_CHARS)
                break

    turn_order: List[str] = []
    users: Dict[str, str] = {}
    assistants: Dict[str, str] = {}
    text_chunks: Dict[str, List[str]] = {}
    edited_files: List[str] = []
    seen_files: set[str] = set()

    for ev in tail_events:
        payload = ev.payload if isinstance(ev.payload, Mapping) else {}
        if payload.get("subagent_thread"):
            continue
        tid = str(ev.turn_id or f"epoch-{ev.run_epoch or 0}")
        if ev.type == AgentStreamEventType.TURN_STARTED:
            summary = payload.get("summary") or payload.get("text")
            if isinstance(summary, str) and summary.strip():
                if tid not in users:
                    turn_order.append(tid)
                users[tid] = _clip(summary, MAX_TURN_USER_CHARS)
                if not first_goal:
                    first_goal = _clip(summary, MAX_FIRST_GOAL_CHARS)
        elif ev.type == AgentStreamEventType.TEXT_DELTA:
            chunk = payload.get("text")
            if isinstance(chunk, str) and chunk:
                if tid not in turn_order:
                    turn_order.append(tid)
                bucket = text_chunks.setdefault(tid, [])
                if sum(len(c) for c in bucket) < MAX_TURN_ASSISTANT_CHARS * 2:
                    bucket.append(chunk)
        elif ev.type == AgentStreamEventType.TURN_COMPLETED:
            final = (
                payload.get("final_text")
                or payload.get("assistant_text")
                or payload.get("summary")
                or ""
            )
            if isinstance(final, str) and final.strip():
                if tid not in turn_order:
                    turn_order.append(tid)
                assistants[tid] = _clip(final, MAX_TURN_ASSISTANT_CHARS)
        elif ev.type == AgentStreamEventType.TOOL_CALL_STARTED:
            _extract_edited_file_from_tool_payload(payload, seen_files, edited_files)

    recent: List[TurnExcerpt] = []
    for tid in turn_order[-MAX_RECENT_TURNS:]:
        user_txt = users.get(tid, "")
        asst_txt = assistants.get(tid) or _clip(
            "".join(text_chunks.get(tid, [])), MAX_TURN_ASSISTANT_CHARS
        )
        if user_txt or asst_txt:
            recent.append(TurnExcerpt(turn_id=tid, user_text=user_txt, assistant_text=asst_txt))

    return (first_goal, tuple(recent), tuple(edited_files[-12:]))


def _list_running_subagents(parent_tab_id: str) -> Tuple[ActiveSubagentBrief, ...]:
    try:
        from .subagents import get_subagent_service

        rows = get_subagent_service().list_subagents(
            parent_tab_id=parent_tab_id, include_closed=False
        )
    except Exception:
        return ()
    active: List[ActiveSubagentBrief] = []
    for row in rows:
        last = row.turns[-1] if row.turns else None
        if last is not None and last.status == SubagentTurnStatus.RUNNING:
            active.append(
                ActiveSubagentBrief(
                    subagent_id=row.id,
                    name=row.name,
                    status=last.status.value,
                    turn_id=last.turn_id,
                    tab_id=row.tab_id,
                )
            )
    return tuple(active)


def render_skeleton_markdown(
    skeleton: HandoffSkeleton,
    *,
    share_text: Optional[str] = None,
    origin: str = "http://localhost:8173",
) -> str:
    """Render an editable handoff prompt starting with the upgraded Copy Link block."""
    header = (share_text or "").strip() or build_tab_share_text(
        skeleton.source_tab_id, origin=origin
    )
    lines: List[str] = [
        header,
        "",
        f"## 会话交接现场（接续自 `{skeleton.source_tab_name}` / `{skeleton.source_tab_id}`）",
        "",
    ]

    if skeleton.first_goal:
        lines.append("### 原始目标")
        lines.append(skeleton.first_goal)
        lines.append("")

    if skeleton.recent_turns:
        lines.append(f"### 最近 {len(skeleton.recent_turns)} 轮关键进展")
        for idx, turn in enumerate(skeleton.recent_turns, 1):
            if turn.user_text:
                lines.append(f"- **轮次 {idx} 指令**：{turn.user_text}")
            if turn.assistant_text:
                lines.append(f"  - **结论**：{turn.assistant_text}")
        lines.append("")

    if skeleton.cwd or skeleton.git_state is not None:
        lines.append("### 当前工作目录与 Git 现场")
        if skeleton.cwd:
            lines.append(f"- **目录**：`{skeleton.cwd}`")
        gs = skeleton.git_state
        if gs is not None:
            branch_label = "(detached HEAD)" if gs.detached else (gs.branch or "(unknown)")
            head_part = f" | HEAD: `{gs.head_commit}`" if gs.head_commit else ""
            lines.append(
                f"- **分支**：`{branch_label}`{head_part} | "
                f"已改文件 {gs.dirty_count} 个，未跟踪 {gs.untracked_count} 个"
            )
            if gs.dirty_files:
                lines.append(f"- **脏文件**：{', '.join(f'`{f}`' for f in gs.dirty_files[:12])}")
        if skeleton.edited_files:
            lines.append(
                f"- **近期写入文件**：{', '.join(f'`{f}`' for f in skeleton.edited_files[:10])}"
            )
        if skeleton.git_diff_stat:
            lines.append("```text")
            lines.append(skeleton.git_diff_stat)
            lines.append("```")
        lines.append("")

    if skeleton.running_subagents:
        lines.append("### 仍在运行的关联子代理")
        for sub in skeleton.running_subagents:
            turn_note = f" (turn `{sub.turn_id}`)" if sub.turn_id else ""
            lines.append(
                f"- `{sub.subagent_id}` ({sub.name}) — 状态 `{sub.status}`{turn_note}；"
                f"可用 `claude-hub agent result {sub.subagent_id} --wait` 跟踪"
            )
        lines.append("")

    if skeleton.extra_instruction and skeleton.extra_instruction.strip():
        lines.append("### 补充指令")
        lines.append(skeleton.extra_instruction.strip())
        lines.append("")

    lines.append(handoff_closing_instruction(skeleton.source_tab_id))
    return "\n".join(lines).strip()


def _fast_extract_skeleton_from_sqlite(
    ws_ns: str, sess_ns: str
) -> Tuple[str, Tuple[TurnExcerpt, ...], Tuple[str, ...]]:
    """Read Turn 1 goal, last 3 turns, and edited files directly via SQLite kind index."""
    from .agent_stream.store import AgentStreamStore

    store = AgentStreamStore(ws_ns, sess_ns)
    with store._read_database() as (db, name):
        if name < 0:
            return ("", (), ())
        dictionary = store._dictionary
        lifecycle_rows = db.execute(
            "SELECT sequence, turn_id, kind, body FROM stream_events "
            "WHERE name=? AND kind IN ('turn_started', 'turn_completed') "
            "ORDER BY sequence ASC",
            (name,),
        ).fetchall()
        tool_rows = db.execute(
            "SELECT body FROM stream_events "
            "WHERE name=? AND kind='tool_call_started' "
            "ORDER BY sequence DESC LIMIT 200",
            (name,),
        ).fetchall()

        first_goal = ""
        turn_order: List[str] = []
        users: Dict[str, str] = {}
        assistants: Dict[str, str] = {}

        for _seq, col_tid, kind, body in lifecycle_rows:
            try:
                ev = unpack(body, dictionary)
            except Exception:
                continue
            payload = ev.get("payload")
            if not isinstance(payload, Mapping) or payload.get("subagent_thread"):
                continue
            tid = str(col_tid or ev.get("turn_id") or f"epoch-{ev.get('run_epoch') or 0}")
            if kind == "turn_started":
                summary = payload.get("summary") or payload.get("text")
                if isinstance(summary, str) and summary.strip():
                    if tid not in turn_order:
                        turn_order.append(tid)
                    users[tid] = _clip(summary, MAX_TURN_USER_CHARS)
                    if not first_goal:
                        first_goal = _clip(summary, MAX_FIRST_GOAL_CHARS)
            elif kind == "turn_completed":
                final = (
                    payload.get("final_text")
                    or payload.get("assistant_text")
                    or payload.get("summary")
                    or ""
                )
                if isinstance(final, str) and final.strip():
                    if tid not in turn_order:
                        turn_order.append(tid)
                    assistants[tid] = _clip(final, MAX_TURN_ASSISTANT_CHARS)

        recent_tids = turn_order[-MAX_RECENT_TURNS:]
        for tid in recent_tids:
            if not assistants.get(tid):
                delta_rows = db.execute(
                    "SELECT body FROM stream_events "
                    "WHERE name=? AND turn_id=? AND kind='text_delta' "
                    "ORDER BY sequence ASC LIMIT 120",
                    (name, tid),
                ).fetchall()
                chunks: List[str] = []
                for (dbody,) in delta_rows:
                    try:
                        dev = unpack(dbody, dictionary)
                    except Exception:
                        continue
                    dpayload = dev.get("payload")
                    if isinstance(dpayload, Mapping):
                        txt = dpayload.get("text")
                        if isinstance(txt, str) and txt:
                            chunks.append(txt)
                if chunks:
                    assistants[tid] = _clip("".join(chunks), MAX_TURN_ASSISTANT_CHARS)

        edited_files: List[str] = []
        seen_files: set[str] = set()
        for (tbody,) in reversed(tool_rows):
            try:
                tev = unpack(tbody, dictionary)
            except Exception:
                continue
            tpayload = tev.get("payload")
            if isinstance(tpayload, Mapping) and not tpayload.get("subagent_thread"):
                _extract_edited_file_from_tool_payload(tpayload, seen_files, edited_files)

        recent: List[TurnExcerpt] = []
        for tid in recent_tids:
            u_txt = users.get(tid, "")
            a_txt = assistants.get(tid, "")
            if u_txt or a_txt:
                recent.append(TurnExcerpt(turn_id=tid, user_text=u_txt, assistant_text=a_txt))
        return (first_goal, tuple(recent), tuple(edited_files[-12:]))


async def build_handoff_package(
    *,
    source_tab_id: str,
    source_tab_name: str,
    cwd: Optional[str] = None,
    stream_namespace: Optional[Tuple[str, str]] = None,
    head_events: Optional[Sequence[AgentStreamEvent]] = None,
    tail_events: Optional[Sequence[AgentStreamEvent]] = None,
    running_subagents: Optional[Sequence[ActiveSubagentBrief]] = None,
    extra_instruction: Optional[str] = None,
    share_text: Optional[str] = None,
    origin: str = "http://localhost:8173",
    git_budget_seconds: float = SKELETON_GIT_BUDGET_SECONDS,
) -> HandoffPackage:
    """Build a bounded (<= 12 KiB), secret-redacted handoff draft in <0.2s with 0 LLM calls."""
    started = time.monotonic()

    async def _load_turns() -> Tuple[str, Tuple[TurnExcerpt, ...], Tuple[str, ...]]:
        if head_events is not None or tail_events is not None:
            return extract_turns_from_events(head_events or (), tail_events or ())
        ws_ns, sess_ns = stream_namespace or ("terminal-tabs", f"terminal-tab-{source_tab_id}")
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_fast_extract_skeleton_from_sqlite, ws_ns, sess_ns),
                timeout=SKELETON_STREAM_TIMEOUT_SECONDS,
            )
        except Exception:
            return ("", (), ())

    (first_goal, recent_turns, edited_files), (git_state, git_diff_stat) = await asyncio.gather(
        _load_turns(),
        asyncio.to_thread(_probe_git_snapshot, cwd, budget_seconds=git_budget_seconds),
    )
    subs = (
        tuple(running_subagents)
        if running_subagents is not None
        else _list_running_subagents(source_tab_id)
    )
    skeleton = HandoffSkeleton(
        source_tab_id=source_tab_id,
        source_tab_name=source_tab_name,
        cwd=cwd,
        first_goal=first_goal,
        recent_turns=recent_turns,
        edited_files=edited_files,
        git_state=git_state,
        git_diff_stat=git_diff_stat,
        running_subagents=subs,
        extra_instruction=extra_instruction,
    )

    closing = mask_secrets(handoff_closing_instruction(source_tab_id))
    rendered = render_skeleton_markdown(skeleton, share_text=share_text, origin=origin)
    redacted = mask_secrets(rendered)
    bounded = _truncate_utf8_bytes(redacted, HANDOFF_MAX_BYTES, preserve_tail=closing)
    elapsed_ms = int((time.monotonic() - started) * 1000)

    return HandoffPackage(
        source_tab_id=source_tab_id,
        draft_text=bounded,
        summary_mode="deterministic",
        elapsed_ms=elapsed_ms,
        draft_bytes=len(bounded.encode("utf-8")),
        skeleton=skeleton,
    )


# ── compact multi-turn history digest (tab history / stream digest) ──────


@dataclass
class _RawTurnRecord:
    turn_id: str
    start_seq: int
    end_seq: int
    user_text: str = ""
    assistant_text: str = ""
    tool_search_blob: str = ""


def _summarize_tool_arg(args: Any) -> str:
    if isinstance(args, Mapping):
        for key in (
            "file_path",
            "path",
            "AbsolutePath",
            "TargetFile",
            "command",
            "cmd",
            "query",
            "pattern",
            "url",
            "skill",
        ):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                return f"{key}={_clip(val.strip(), DIGEST_TOOL_ARGS_CHARS)}"
        if args:
            try:
                dumped = json.dumps(dict(args), ensure_ascii=False, sort_keys=True)
                return _clip(dumped, DIGEST_TOOL_ARGS_CHARS)
            except Exception:
                pass
    elif isinstance(args, str) and args.strip():
        return _clip(args.strip(), DIGEST_TOOL_ARGS_CHARS)
    return ""


def _build_tool_summaries_from_events(
    raw_events: Iterable[Tuple[str, Optional[str], Mapping[str, Any]]],
) -> Tuple[str, ...]:
    """Pair ``tool_call_started`` and ``tool_call_completed`` into concise 1-line summaries."""
    order: List[str] = []
    started_info: Dict[str, Tuple[str, str]] = {}
    completed_info: Dict[str, Tuple[str, str]] = {}

    for idx, (kind, call_id, payload) in enumerate(raw_events):
        if payload.get("subagent_thread"):
            continue
        cid = str(call_id or payload.get("tool_call_id") or payload.get("call_id") or f"call-{idx}")
        if kind == "tool_call_started":
            name = str(payload.get("name") or "tool").strip()
            arg_str = _summarize_tool_arg(payload.get("args") or payload.get("input"))
            if cid not in started_info:
                order.append(cid)
            started_info[cid] = (name, arg_str)
        elif kind == "tool_call_completed":
            status = str(payload.get("status") or "completed").strip()
            exit_code = payload.get("exit_code")
            if isinstance(exit_code, int) and exit_code != 0 and "exit=" not in status:
                status = f"{status} exit={exit_code}"
            res = payload.get("result") or payload.get("output") or ""
            res_str = _clip(str(res), DIGEST_TOOL_RESULT_CHARS) if res else ""
            if cid not in started_info and cid not in completed_info:
                order.append(cid)
                started_info[cid] = (str(payload.get("name") or "tool").strip(), "")
            completed_info[cid] = (status, res_str)

    summaries: List[str] = []
    for cid in order[:DIGEST_MAX_TOOL_SUMMARIES]:
        name, arg_str = started_info.get(cid, ("tool", ""))
        status, res_str = completed_info.get(cid, ("running", ""))
        arg_part = f"({arg_str})" if arg_str else ""
        res_part = f": {res_str}" if res_str else ""
        summaries.append(mask_secrets(f"`{name}`{arg_part} -> [{status}]{res_part}"))
    return tuple(summaries)


def _extract_compaction_summary_from_payload(
    kind: str, payload: Mapping[str, Any]
) -> Tuple[Optional[str], bool]:
    """Return ``(summary_text, is_compaction_event)`` if payload carries compaction info."""
    if kind == "status":
        for key in ("compaction_summary", "condensed_summary", "summary"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return (_clip(val.strip(), DIGEST_COMPACTION_SUMMARY_CHARS), True)
        pstatus = str(payload.get("provider_status") or "").strip().lower()
        if pstatus in {"context_condensed", "context_compacted", "compacted"}:
            if payload.get("error"):
                return (None, False)
            for key in ("info", "detail", "text"):
                val = payload.get(key)
                if isinstance(val, str) and val.strip():
                    cleaned = val.strip()
                    if cleaned not in {"Condensing context…", "Context condensed"}:
                        return (_clip(cleaned, DIGEST_COMPACTION_SUMMARY_CHARS), True)
            return (None, True)
    elif kind == "turn_started":
        raw_txt = str(payload.get("summary") or payload.get("text") or "")
        match = _SUMMARY_TAG_RE.search(raw_txt)
        if match and match.group(1).strip():
            return (_clip(match.group(1).strip(), DIGEST_COMPACTION_SUMMARY_CHARS), True)
    return (None, False)


def _read_digest_data_from_sqlite(
    ws_ns: str,
    sess_ns: str,
    *,
    turn_filter: Optional[int] = None,
) -> Tuple[Optional[str], List[_RawTurnRecord], List[str], Dict[int, Tuple[str, ...]]]:
    """Read compact turn list, compaction summary, edited files, and optional turn tools."""
    from .agent_stream.fork_seed import read_seed_sidecar
    from .agent_stream.store import AgentStreamStore

    store = AgentStreamStore(ws_ns, sess_ns)
    compaction_summary: Optional[str] = None
    compaction_count = 0
    turn_order: List[str] = []
    turns_by_id: Dict[str, _RawTurnRecord] = {}
    edited_files: List[str] = []
    seen_files: set[str] = set()
    turn_tools: Dict[int, Tuple[str, ...]] = {}

    with store._read_database() as (db, name):
        if name >= 0:
            dictionary = store._dictionary
            lifecycle_rows = db.execute(
                "SELECT sequence, turn_id, kind, body FROM stream_events "
                "WHERE name=? AND kind IN ('turn_started', 'turn_completed', 'status') "
                "ORDER BY sequence ASC",
                (name,),
            ).fetchall()
            tool_start_rows = db.execute(
                "SELECT sequence, turn_id, body FROM stream_events "
                "WHERE name=? AND kind='tool_call_started' "
                "ORDER BY sequence DESC LIMIT 300",
                (name,),
            ).fetchall()

            for seq, col_tid, kind, body in lifecycle_rows:
                try:
                    ev = unpack(body, dictionary)
                except Exception:
                    continue
                payload = ev.get("payload")
                if not isinstance(payload, Mapping) or payload.get("subagent_thread"):
                    continue
                csum, is_comp = _extract_compaction_summary_from_payload(kind, payload)
                if is_comp:
                    compaction_count += 1
                if csum:
                    compaction_summary = csum
                if kind == "status":
                    continue

                tid = str(col_tid or ev.get("turn_id") or f"epoch-{ev.get('run_epoch') or 0}")
                rec = turns_by_id.get(tid)
                if rec is None:
                    rec = _RawTurnRecord(turn_id=tid, start_seq=int(seq), end_seq=int(seq))
                    turns_by_id[tid] = rec
                    turn_order.append(tid)
                else:
                    rec.end_seq = max(rec.end_seq, int(seq))

                if kind == "turn_started":
                    utxt = payload.get("summary") or payload.get("text")
                    if isinstance(utxt, str) and utxt.strip() and not rec.user_text:
                        rec.user_text = utxt.strip()
                elif kind == "turn_completed":
                    atxt = (
                        payload.get("assistant_text")
                        or payload.get("final_text")
                        or payload.get("summary")
                    )
                    if isinstance(atxt, str) and atxt.strip():
                        rec.assistant_text = atxt.strip()

            # Fill missing assistant_text from text_delta for in-flight or delta-only turns.
            for tid in turn_order:
                rec = turns_by_id[tid]
                if not rec.assistant_text:
                    delta_rows = db.execute(
                        "SELECT sequence, body FROM stream_events "
                        "WHERE name=? AND turn_id=? AND kind='text_delta' "
                        "ORDER BY sequence ASC LIMIT 200",
                        (name, tid),
                    ).fetchall()
                    chunks: List[str] = []
                    for dseq, dbody in delta_rows:
                        rec.end_seq = max(rec.end_seq, int(dseq))
                        try:
                            dev = unpack(dbody, dictionary)
                        except Exception:
                            continue
                        dpayload = dev.get("payload")
                        if isinstance(dpayload, Mapping):
                            txt = dpayload.get("text")
                            if isinstance(txt, str) and txt:
                                chunks.append(txt)
                    if chunks:
                        rec.assistant_text = "".join(chunks).strip()

            for tseq, t_tid, tbody in reversed(tool_start_rows):
                try:
                    tev = unpack(tbody, dictionary)
                except Exception:
                    continue
                tpayload = tev.get("payload")
                if not isinstance(tpayload, Mapping) or tpayload.get("subagent_thread"):
                    continue
                _extract_edited_file_from_tool_payload(tpayload, seen_files, edited_files)
                resolved_tid = str(t_tid or tev.get("turn_id") or "")
                if resolved_tid in turns_by_id:
                    trec = turns_by_id[resolved_tid]
                    trec.end_seq = max(trec.end_seq, int(tseq))
                    tname = str(tpayload.get("name") or "")
                    targ = _summarize_tool_arg(tpayload.get("args") or tpayload.get("input"))
                    if len(trec.tool_search_blob) < 1200:
                        trec.tool_search_blob += f" {tname} {targ}"

            valid_turns = [
                turns_by_id[tid]
                for tid in turn_order
                if turns_by_id[tid].user_text or turns_by_id[tid].assistant_text
            ]

            if turn_filter is not None and 1 <= turn_filter <= len(valid_turns):
                target = valid_turns[turn_filter - 1]
                upper_seq = (
                    valid_turns[turn_filter].start_seq - 1
                    if turn_filter < len(valid_turns)
                    else max(target.end_seq + 10000, 999_999_999)
                )
                trows = db.execute(
                    "SELECT kind, body FROM stream_events "
                    "WHERE name=? AND sequence>=? AND sequence<=? "
                    "AND kind IN ('tool_call_started', 'tool_call_completed') "
                    "ORDER BY sequence ASC LIMIT 300",
                    (name, target.start_seq, upper_seq),
                ).fetchall()
                unpacked_tools: List[Tuple[str, Optional[str], Mapping[str, Any]]] = []
                for tkind, tbody in trows:
                    try:
                        tev = unpack(tbody, dictionary)
                    except Exception:
                        continue
                    ev_tid = str(tev.get("turn_id") or "")
                    if ev_tid and ev_tid != target.turn_id:
                        continue
                    tpayload = tev.get("payload")
                    if isinstance(tpayload, Mapping):
                        unpacked_tools.append((tkind, tev.get("call_id"), tpayload))
                turn_tools[turn_filter] = _build_tool_summaries_from_events(unpacked_tools)
        else:
            valid_turns = []

    if not compaction_summary:
        try:
            seed = read_seed_sidecar(ws_ns, sess_ns)
            if isinstance(seed, str) and seed.strip():
                compaction_summary = _clip(seed.strip(), DIGEST_COMPACTION_SUMMARY_CHARS)
        except Exception:
            pass
    if not compaction_summary and compaction_count > 0:
        compaction_summary = f"Context condensed (共触发 {compaction_count} 次历史上下文自动压缩)"

    return (compaction_summary, valid_turns, edited_files[-20:], turn_tools)


def _read_digest_data_from_events(
    events: Sequence[AgentStreamEvent],
    *,
    turn_filter: Optional[int] = None,
) -> Tuple[Optional[str], List[_RawTurnRecord], List[str], Dict[int, Tuple[str, ...]]]:
    """In-memory equivalent of ``_read_digest_data_from_sqlite`` for direct event sequences."""
    compaction_summary: Optional[str] = None
    compaction_count = 0
    turn_order: List[str] = []
    turns_by_id: Dict[str, _RawTurnRecord] = {}
    deltas_by_tid: Dict[str, List[str]] = {}
    tools_by_tid: Dict[str, List[Tuple[str, Optional[str], Mapping[str, Any]]]] = {}
    edited_files: List[str] = []
    seen_files: set[str] = set()

    for idx, ev in enumerate(events):
        payload = ev.payload if isinstance(ev.payload, Mapping) else {}
        if payload.get("subagent_thread"):
            continue
        kind = ev.type.value
        csum, is_comp = _extract_compaction_summary_from_payload(kind, payload)
        if is_comp:
            compaction_count += 1
        if csum:
            compaction_summary = csum
        if ev.type == AgentStreamEventType.STATUS:
            continue

        tid = str(ev.turn_id or f"epoch-{ev.run_epoch or 0}")
        seq = ev.stream_sequence if ev.stream_sequence >= 0 else idx
        if ev.type in {
            AgentStreamEventType.TURN_STARTED,
            AgentStreamEventType.TURN_COMPLETED,
            AgentStreamEventType.TEXT_DELTA,
        }:
            rec = turns_by_id.get(tid)
            if rec is None:
                rec = _RawTurnRecord(turn_id=tid, start_seq=seq, end_seq=seq)
                turns_by_id[tid] = rec
                turn_order.append(tid)
            else:
                rec.end_seq = max(rec.end_seq, seq)

            if ev.type == AgentStreamEventType.TURN_STARTED:
                utxt = payload.get("summary") or payload.get("text")
                if isinstance(utxt, str) and utxt.strip() and not rec.user_text:
                    rec.user_text = utxt.strip()
            elif ev.type == AgentStreamEventType.TURN_COMPLETED:
                atxt = (
                    payload.get("assistant_text")
                    or payload.get("final_text")
                    or payload.get("summary")
                )
                if isinstance(atxt, str) and atxt.strip():
                    rec.assistant_text = atxt.strip()
            elif ev.type == AgentStreamEventType.TEXT_DELTA:
                chunk = payload.get("text")
                if isinstance(chunk, str) and chunk:
                    deltas_by_tid.setdefault(tid, []).append(chunk)
        elif ev.type in {
            AgentStreamEventType.TOOL_CALL_STARTED,
            AgentStreamEventType.TOOL_CALL_COMPLETED,
        }:
            tools_by_tid.setdefault(tid, []).append((kind, ev.call_id, payload))
            if ev.type == AgentStreamEventType.TOOL_CALL_STARTED:
                _extract_edited_file_from_tool_payload(payload, seen_files, edited_files)
                if tid in turns_by_id:
                    tname = str(payload.get("name") or "")
                    targ = _summarize_tool_arg(payload.get("args") or payload.get("input"))
                    turns_by_id[tid].tool_search_blob += f" {tname} {targ}"

    for tid in turn_order:
        rec = turns_by_id[tid]
        if not rec.assistant_text and deltas_by_tid.get(tid):
            rec.assistant_text = "".join(deltas_by_tid[tid]).strip()

    valid_turns = [
        turns_by_id[tid]
        for tid in turn_order
        if turns_by_id[tid].user_text or turns_by_id[tid].assistant_text
    ]
    turn_tools: Dict[int, Tuple[str, ...]] = {}
    if turn_filter is not None and 1 <= turn_filter <= len(valid_turns):
        target_tid = valid_turns[turn_filter - 1].turn_id
        turn_tools[turn_filter] = _build_tool_summaries_from_events(
            tools_by_tid.get(target_tid, [])
        )

    if not compaction_summary and compaction_count > 0:
        compaction_summary = f"Context condensed (共触发 {compaction_count} 次历史上下文自动压缩)"

    return (compaction_summary, valid_turns, edited_files[-20:], turn_tools)


def _render_history_digest_markdown(
    *,
    tab_id: str,
    tab_name: str,
    mode: DigestMode,
    total_turns: int,
    turn_filter: Optional[int],
    search_query: Optional[str],
    compaction_summary: Optional[str],
    turns: Sequence[TabTurnDigest],
    edited_files: Sequence[str],
) -> str:
    lines: List[str] = [
        f"## 会话紧凑脉络：`{tab_name}` (`{tab_id}`) — 共 {total_turns} 轮",
        "",
    ]

    if compaction_summary:
        lines.append("### 历史压缩摘要")
        lines.append(compaction_summary)
        lines.append("")

    if mode == "turn":
        lines.append(f"### 第 {turn_filter} 轮深挖详情")
        if not turns:
            lines.append(f"未找到第 {turn_filter} 轮记录（当前共 {total_turns} 轮）。")
            lines.append("")
        else:
            t = turns[0]
            lines.append(f"- **Turn ID**: `{t.turn_id}`")
            if t.user_text:
                lines.append(f"- **用户指令**：\n{t.user_text}")
            if t.tool_summaries:
                lines.append(f"- **关键工具调用 ({len(t.tool_summaries)})**：")
                for ts in t.tool_summaries:
                    lines.append(f"  - {ts}")
            if t.assistant_text:
                lines.append(f"- **助手最终回复**：\n{t.assistant_text}")
            lines.append("")
    elif mode == "search":
        lines.append(f"### 关键词检索：`{search_query}`（命中 {len(turns)} / {total_turns} 轮）")
        if not turns:
            lines.append("未命中任何轮次。")
            lines.append("")
        else:
            for t in turns:
                lines.append(f"- **第 {t.turn_number} 轮 (`{t.turn_id}`)**")
                if t.user_text:
                    lines.append(f"  - **指令**：{t.user_text}")
                if t.assistant_text:
                    lines.append(f"  - **结论**：{t.assistant_text}")
            lines.append("")
    else:
        lines.append(f"### 全轮问答脉络（1..{total_turns} 轮，已剥离中间工具噪音）")
        if not turns:
            lines.append("（暂无已记录的对话轮次）")
            lines.append("")
        else:
            for t in turns:
                lines.append(f"- **第 {t.turn_number} 轮 (`{t.turn_id}`)**")
                if t.user_text:
                    lines.append(f"  - **指令**：{t.user_text}")
                if t.assistant_text:
                    lines.append(f"  - **结论**：{t.assistant_text}")
            lines.append("")

    if edited_files:
        lines.append("### 近期编辑过的文件")
        lines.append(", ".join(f"`{f}`" for f in edited_files[:15]))
        lines.append("")

    lines.append(
        f"提示：深挖单轮完整问答与工具摘要请运行 `claude-hub tab history {tab_id} --turn <N>`；"
        f'按关键词过滤请运行 `claude-hub tab history {tab_id} --search "<keyword>"`。'
    )
    return "\n".join(lines).strip()


async def build_tab_history_digest(
    *,
    tab_id: str,
    tab_name: str = "Chat",
    stream_namespace: Optional[Tuple[str, str]] = None,
    turn: Optional[int] = None,
    search: Optional[str] = None,
    events: Optional[Sequence[AgentStreamEvent]] = None,
    max_bytes: int = DIGEST_MAX_BYTES,
) -> TabHistoryDigest:
    """Build a compact (<= 12 KiB), secret-redacted multi-turn history digest."""
    ws_ns, sess_ns = stream_namespace or ("terminal-tabs", f"terminal-tab-{tab_id}")
    clean_search = search.strip() if isinstance(search, str) and search.strip() else None

    if events is not None:
        raw_comp, raw_turns, raw_files, turn_tools = _read_digest_data_from_events(
            events, turn_filter=turn
        )
    else:
        raw_comp, raw_turns, raw_files, turn_tools = await asyncio.to_thread(
            _read_digest_data_from_sqlite,
            ws_ns,
            sess_ns,
            turn_filter=turn,
        )

    total_turns = len(raw_turns)
    redacted_comp = mask_secrets(raw_comp) if raw_comp else None
    redacted_files = tuple(mask_secrets(f) for f in raw_files)

    if turn is not None:
        mode: DigestMode = "turn"
    elif clean_search is not None:
        mode = "search"
    else:
        mode = "overview"

    # Adapt per-turn char budget when overview has many turns so all turns fit in 12 KiB.
    if mode == "overview" and total_turns > 12:
        scale = max(0.35, min(1.0, 14.0 / float(total_turns)))
        overview_u_limit = max(120, int(DIGEST_OVERVIEW_USER_CHARS * scale))
        overview_a_limit = max(180, int(DIGEST_OVERVIEW_ASSISTANT_CHARS * scale))
    else:
        overview_u_limit = DIGEST_OVERVIEW_USER_CHARS
        overview_a_limit = DIGEST_OVERVIEW_ASSISTANT_CHARS

    selected_turns: List[TabTurnDigest] = []
    needle = clean_search.lower() if clean_search else None

    for idx, rturn in enumerate(raw_turns, 1):
        if turn is not None and idx != turn:
            continue
        if needle is not None:
            haystack = (
                f"{rturn.user_text}\n{rturn.assistant_text}\n{rturn.tool_search_blob}".lower()
            )
            if needle not in haystack:
                continue

        if mode == "turn":
            u_clipped = _clip(rturn.user_text, DIGEST_TURN_USER_CHARS)
            a_clipped = _clip(rturn.assistant_text, DIGEST_TURN_ASSISTANT_CHARS)
            tools = turn_tools.get(idx, ())
        elif mode == "search" and clean_search:
            u_clipped = _clip_around_keyword(
                rturn.user_text, clean_search, DIGEST_SEARCH_USER_CHARS
            )
            a_clipped = _clip_around_keyword(
                rturn.assistant_text, clean_search, DIGEST_SEARCH_ASSISTANT_CHARS
            )
            tools = ()
        else:
            u_clipped = _clip(rturn.user_text, overview_u_limit)
            a_clipped = _clip(rturn.assistant_text, overview_a_limit)
            tools = ()

        selected_turns.append(
            TabTurnDigest(
                turn_number=idx,
                turn_id=rturn.turn_id,
                user_text=mask_secrets(u_clipped),
                assistant_text=mask_secrets(a_clipped),
                tool_summaries=tools,
            )
        )

    raw_md = _render_history_digest_markdown(
        tab_id=tab_id,
        tab_name=tab_name,
        mode=mode,
        total_turns=total_turns,
        turn_filter=turn,
        search_query=clean_search,
        compaction_summary=redacted_comp,
        turns=selected_turns,
        edited_files=redacted_files,
    )
    redacted_md = mask_secrets(raw_md)
    bounded_md = _truncate_utf8_bytes(redacted_md, max_bytes)

    return TabHistoryDigest(
        tab_id=tab_id,
        tab_name=tab_name,
        workspace_id=ws_ns,
        stream_session_id=sess_ns,
        mode=mode,
        total_turns=total_turns,
        matched_turns=len(selected_turns),
        turn_filter=turn,
        search_query=clean_search,
        compaction_summary=redacted_comp,
        turns=tuple(selected_turns),
        edited_files=redacted_files,
        markdown=bounded_md,
        digest_bytes=len(bounded_md.encode("utf-8")),
    )


# ── bidirectional handoff link persistence ───────────────────────────────


def _handoff_links_path() -> Path:
    return resolve_runtime_home() / "handoff_links.json"


def _load_handoff_links() -> Dict[str, Any]:
    try:
        raw = read_document(_handoff_links_path())
    except FileNotFoundError:
        return {"version": 1, "predecessors": {}, "successors": {}}
    if isinstance(raw, dict):
        predecessors = raw.get("predecessors")
        successors = raw.get("successors")
        if isinstance(predecessors, dict) and isinstance(successors, dict):
            return {
                "version": 1,
                "predecessors": dict(predecessors),
                "successors": {
                    str(k): list(v) for k, v in successors.items() if isinstance(v, list)
                },
            }
    return {"version": 1, "predecessors": {}, "successors": {}}


def record_handoff_link(source_tab_id: str, new_tab_id: str) -> None:
    """Persist bidirectional ``source_tab_id <-> new_tab_id`` handoff linkage."""
    if not source_tab_id or not new_tab_id or source_tab_id == new_tab_id:
        return
    try:
        data = _load_handoff_links()
        predecessors: Dict[str, str] = data["predecessors"]
        successors: Dict[str, List[str]] = data["successors"]
        predecessors[new_tab_id] = source_tab_id
        existing = [tid for tid in successors.get(source_tab_id, []) if tid != new_tab_id]
        existing.append(new_tab_id)
        successors[source_tab_id] = existing[-20:]
        # Bound total map size for long-lived runtimes.
        if len(predecessors) > MAX_STORED_HANDOFF_LINKS:
            drop_keys = list(predecessors.keys())[: len(predecessors) - MAX_STORED_HANDOFF_LINKS]
            for key in drop_keys:
                predecessors.pop(key, None)
        write_document(_handoff_links_path(), data)
    except Exception:
        logger.debug(
            "Failed to persist handoff link %s -> %s",
            source_tab_id,
            new_tab_id,
            exc_info=True,
        )


def get_handoff_links(tab_id: str) -> Dict[str, Any]:
    """Return ``predecessor_tab_id`` and ``successor_tab_ids`` for ``tab_id``."""
    try:
        data = _load_handoff_links()
        return {
            "predecessor_tab_id": data["predecessors"].get(tab_id),
            "successor_tab_ids": list(data["successors"].get(tab_id, [])),
        }
    except Exception:
        return {"predecessor_tab_id": None, "successor_tab_ids": []}
