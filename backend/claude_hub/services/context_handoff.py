"""Fast, bounded main-chat context handoff generator for one-click clean-tab continuation.

Builds a compact, editable handoff draft (<= 12 KiB UTF-8, redacted via ``mask_secrets``)
without ever feeding a 200K-token old conversation back into the primary model:

1. **Layer 1 — Deterministic fact skeleton (<= 0.5s budget, 0 LLM tokens, never fails)**:
   - Turn 1 original user goal
   - Recent 3 turns (user instructions + assistant conclusions)
   - Live ``cwd`` git status & ``git diff --stat``
   - Still-running Hub subagents linked to the source tab
2. **Layer 2 — Optional lightweight summary (strict 3.0s hard timeout)**:
   - Distills the skeleton into <= 5 crisp points (已完成结论 / 已证伪死胡同 / 下一步待办).
   - On timeout, missing lightweight quota/endpoint, or any error, degrades immediately
     with zero blocking to the pure deterministic Layer 1 skeleton.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from ..models.agent_stream import AgentStreamEvent, AgentStreamEventType
from ..models.subagent import SubagentSalvageGitState, SubagentTurnStatus
from .agent_stream.redaction import mask_secrets
from .local_storage import read_document, write_document
from .runtime_isolation import resolve_runtime_home
from .subagent_salvage import probe_workspace

logger = logging.getLogger(__name__)

HANDOFF_MAX_BYTES = 12 * 1024
LIGHTWEIGHT_SUMMARY_TIMEOUT_SECONDS = 3.0
SKELETON_GIT_BUDGET_SECONDS = 0.45
SKELETON_DIFF_STAT_TIMEOUT_SECONDS = 0.20
SKELETON_STREAM_TIMEOUT_SECONDS = 0.40
MAX_FIRST_GOAL_CHARS = 600
MAX_TURN_USER_CHARS = 500
MAX_TURN_ASSISTANT_CHARS = 800
MAX_DIFF_STAT_CHARS = 1500
MAX_RECENT_TURNS = 3
MAX_LIGHTWEIGHT_SUMMARY_CHARS = 2500
MAX_STORED_HANDOFF_LINKS = 1000

SummaryMode = Literal["lightweight_refined", "deterministic", "deterministic_fallback"]
LightweightSummarizer = Callable[[str], Awaitable[Optional[str]]]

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
    }
)
_CONTINUATION_SUFFIX_RE = re.compile(r"\s*\(续(?:\s+(\d+))?\)\s*$")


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
    """Deterministic Layer 1 facts extracted in <= 0.5s with zero LLM tokens."""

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
    lightweight_error: Optional[str] = None


def handoff_tab_name(source_name: str) -> str:
    """Derive a clean continuation tab title without stacking ``(续) (续)``."""
    base = (source_name or "Chat").strip() or "Chat"
    match = _CONTINUATION_SUFFIX_RE.search(base)
    if not match:
        return f"{base} (续)"
    prefix = base[: match.start()].rstrip() or "Chat"
    prev_num = int(match.group(1)) if match.group(1) else 1
    return f"{prefix} (续 {prev_num + 1})"


def _clip(text: str, limit: int) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(1, limit - 1)].rstrip() + "…"


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = "\n\n[... 已按 12KB 上限自动裁剪，原会话仍完整保留]"
    suffix_bytes = suffix.encode("utf-8")
    budget = max(0, max_bytes - len(suffix_bytes))
    clipped = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
    return clipped + suffix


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
    git_state = probe_workspace(cwd, budget_seconds=min(0.30, budget_seconds))
    if git_state is None:
        return (None, None)
    remaining = max(0.0, budget_seconds - (time.monotonic() - started))
    diff_stat = _run_git_diff_stat(cwd, timeout=min(SKELETON_DIFF_STAT_TIMEOUT_SECONDS, remaining))
    return (git_state, diff_stat)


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
            name = str(payload.get("name") or "").strip().lower()
            if ":" in name:
                name = name.rsplit(":", 1)[-1]
            if name in _WRITE_TOOLS:
                args = payload.get("args") or payload.get("input") or {}
                if isinstance(args, Mapping):
                    for key in ("file_path", "path", "AbsolutePath", "TargetFile", "filename"):
                        val = args.get(key)
                        if isinstance(val, str) and val.strip() and val.strip() not in seen_files:
                            seen_files.add(val.strip())
                            edited_files.append(val.strip())
                            break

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
    lightweight_summary: Optional[str] = None,
) -> str:
    """Render a clean, editable Markdown handoff prompt from deterministic facts."""
    lines: List[str] = [
        f"## 会话交接摘要（接续自 `{skeleton.source_tab_name}` / `{skeleton.source_tab_id}`）",
        "",
    ]

    if lightweight_summary and lightweight_summary.strip():
        lines.append("### 核心提炼（轻量快检）")
        lines.append(lightweight_summary.strip()[:MAX_LIGHTWEIGHT_SUMMARY_CHARS])
        lines.append("")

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

    lines.append("请基于以上交接现场直接接续推进，无需重复读取已经验证过的历史内容。")
    return "\n".join(lines).strip()


def _build_lightweight_prompt(skeleton: HandoffSkeleton) -> str:
    body = render_skeleton_markdown(skeleton, lightweight_summary=None)
    return (
        "你是极速上下文交接助手。请根据下面提取的会话事实，输出不超过 5 条简明中文要点，"
        "严格覆盖三类信息：(1) 已完成结论，(2) 已证伪死胡同，(3) 下一步待办。"
        "严禁编造未出现的事实，总字数不超过 400 字。\n\n" + body[:8000]
    )


async def _default_lightweight_summarizer(prompt: str) -> Optional[str]:
    """Optional fast HTTP lightweight summarizer when explicitly configured.

    Zero-overhead fail-fast when no lightweight HTTP endpoint is configured so
    the handoff path never stalls spawning a heavy CLI subprocess.
    """
    endpoint = os.environ.get("CLAUDE_HUB_HANDOFF_SUMMARY_URL", "").strip()
    if not endpoint:
        return None
    import httpx

    api_key = os.environ.get("CLAUDE_HUB_HANDOFF_SUMMARY_API_KEY", "").strip()
    model = os.environ.get("CLAUDE_HUB_HANDOFF_SUMMARY_MODEL", "gpt-4o-mini").strip()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 512,
        "temperature": 0.1,
    }
    async with httpx.AsyncClient(timeout=LIGHTWEIGHT_SUMMARY_TIMEOUT_SECONDS) as client:
        resp = await client.post(endpoint, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    choices = data.get("choices") if isinstance(data, Mapping) else None
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message") if isinstance(choices[0], Mapping) else None
        content = msg.get("content") if isinstance(msg, Mapping) else None
        if isinstance(content, str) and content.strip():
            return content.strip()
    return None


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
    use_lightweight_summary: bool = True,
    lightweight_summarizer: Optional[LightweightSummarizer] = None,
    lightweight_timeout_seconds: float = LIGHTWEIGHT_SUMMARY_TIMEOUT_SECONDS,
    git_budget_seconds: float = SKELETON_GIT_BUDGET_SECONDS,
) -> HandoffPackage:
    """Build a bounded (<= 12 KiB), secret-redacted handoff draft for a new Chat tab."""
    started = time.monotonic()

    async def _load_stream_safe() -> Tuple[Sequence[AgentStreamEvent], Sequence[AgentStreamEvent]]:
        if head_events is not None and tail_events is not None:
            return (head_events, tail_events)
        from .agent_stream.store import AgentStreamStore

        ws_ns, sess_ns = stream_namespace or ("terminal-tabs", f"terminal-tab-{source_tab_id}")
        store = AgentStreamStore(ws_ns, sess_ns)

        async def _load_stream() -> Tuple[Sequence[AgentStreamEvent], Sequence[AgentStreamEvent]]:
            head_page = await store.read_conversation(since_sequence=-1, limit=30, compact=True)
            tail_page = await store.read_conversation_tail(
                before_sequence=None, limit=300, compact=True
            )
            return (head_page.events, tail_page.events)

        try:
            loaded_head, loaded_tail = await asyncio.wait_for(
                _load_stream(), timeout=SKELETON_STREAM_TIMEOUT_SECONDS
            )
        except Exception:
            loaded_head, loaded_tail = (), ()
        return (
            loaded_head if head_events is None else head_events,
            loaded_tail if tail_events is None else tail_events,
        )

    (resolved_head, resolved_tail), (git_state, git_diff_stat) = await asyncio.gather(
        _load_stream_safe(),
        asyncio.to_thread(_probe_git_snapshot, cwd, budget_seconds=git_budget_seconds),
    )
    first_goal, recent_turns, edited_files = extract_turns_from_events(resolved_head, resolved_tail)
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

    summary_mode: SummaryMode = "deterministic"
    lightweight_text: Optional[str] = None
    lightweight_error: Optional[str] = None

    if use_lightweight_summary:
        summarizer = lightweight_summarizer or _default_lightweight_summarizer
        # Redact secrets BEFORE sending any text to an external summarizer endpoint.
        prompt = mask_secrets(_build_lightweight_prompt(skeleton))
        try:
            candidate = await asyncio.wait_for(
                summarizer(prompt),
                timeout=max(0.05, float(lightweight_timeout_seconds)),
            )
            if isinstance(candidate, str) and candidate.strip():
                lightweight_text = candidate.strip()
                summary_mode = "lightweight_refined"
            else:
                summary_mode = "deterministic_fallback"
        except asyncio.TimeoutError:
            lightweight_error = (
                f"lightweight summarizer timed out after {lightweight_timeout_seconds:.1f}s"
            )
            summary_mode = "deterministic_fallback"
        except Exception as exc:
            lightweight_error = str(exc) or type(exc).__name__
            summary_mode = "deterministic_fallback"

    rendered = render_skeleton_markdown(skeleton, lightweight_summary=lightweight_text)
    redacted = mask_secrets(rendered)
    bounded = _truncate_utf8_bytes(redacted, HANDOFF_MAX_BYTES)
    elapsed_ms = int((time.monotonic() - started) * 1000)

    return HandoffPackage(
        source_tab_id=source_tab_id,
        draft_text=bounded,
        summary_mode=summary_mode,
        elapsed_ms=elapsed_ms,
        draft_bytes=len(bounded.encode("utf-8")),
        skeleton=skeleton,
        lightweight_error=lightweight_error,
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
        predecessor = data["predecessors"].get(tab_id)
        successors = data["successors"].get(tab_id, [])
        return {
            "predecessor_tab_id": predecessor if isinstance(predecessor, str) else None,
            "successor_tab_ids": [str(s) for s in successors if isinstance(s, str)],
        }
    except Exception:
        return {"predecessor_tab_id": None, "successor_tab_ids": []}
