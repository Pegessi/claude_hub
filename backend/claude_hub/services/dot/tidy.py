"""Isolated one-shot ephemeral worker runner for Dot's periodic memory tidy.

Runs memory consolidation in a disposable background Chat worker session so
long tidy tool chains never append to the user's resident Dot Chat timeline or
evict its KV-Cache prefix.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Optional

from ..agent_stream.redaction import mask_secrets
from .prompts import TIDY_MESSAGE, TOOL_GUIDE
from .storage.store import DotStore

logger = logging.getLogger(__name__)

TidyModelCaller = Callable[[str], Awaitable[str]]
_TIDY_TURN_TIMEOUT_SECONDS = 300
_TIDY_JOURNAL_ENTRIES = 40
_TIDY_JOURNAL_CHARS = 6000


def build_isolated_tidy_prompt(
    store: DotStore,
    *,
    base_message: Optional[str] = None,
) -> str:
    """Build a self-contained background tidy prompt for an ephemeral worker turn."""
    store.ensure()
    instructions = (base_message or TIDY_MESSAGE).strip()

    focus_lines = [
        f"- [{item.get('id')}] P{item.get('priority', 3)} {mask_secrets(str(item.get('title') or ''))}"
        for item in store.list_focus()
    ]
    recent_journal = [
        f"- {mask_secrets(line)}"
        for line in store.recent_journal(_TIDY_JOURNAL_ENTRIES, _TIDY_JOURNAL_CHARS)
    ]
    lesson_lines = [
        f"- [{item.get('id')}] {mask_secrets(str(item.get('rule') or ''))}"
        for item in store.list_lessons()[:20]
    ]

    sections: list[str] = [
        instructions,
        "",
        "## Isolation contract",
        "- You are an isolated, one-shot background tidy worker — NOT the resident interactive Dot chat.",
        "- Persist memory updates directly via `claude-hub dot remember|forget|focus|lessons` CLI commands.",
        "- Do NOT send conversational messages or long logs to the resident Dot chat tab.",
        f"- Dot memory home: `{store.home}`",
        "",
        TOOL_GUIDE.strip(),
    ]
    if focus_lines:
        sections.extend(["", "## Current Focus", *focus_lines])
    if lesson_lines:
        sections.extend(["", "## Current Brief Lessons", *lesson_lines])
    if recent_journal:
        sections.extend(["", "## Recent Journal Entries (since last pass)", *recent_journal])
    else:
        sections.extend(["", "## Recent Journal Entries", "- (none)"])
    return "\n".join(sections).strip()


def _resolve_tidy_host_workspace_id() -> str:
    from ...models import ExecutionTarget
    from ..workspace_manager import workspace_manager

    for ws in workspace_manager.list_workspaces():
        if ws.target == ExecutionTarget.LOCAL:
            return ws.id
    workspaces = workspace_manager.list_workspaces()
    if workspaces:
        return workspaces[0].id
    raise RuntimeError("No Agent Workspace is available for isolated Dot tidy")


async def _shield_archive_tidy_session(workspace_id: str, session_id: str) -> None:
    from ..workspace_manager import workspace_manager

    try:
        await asyncio.shield(workspace_manager.archive_session(workspace_id, session_id))
    except Exception:  # pragma: no cover - cleanup is best effort
        logger.warning(
            "dot tidy: failed to archive ephemeral session %s", session_id, exc_info=True
        )


async def _run_ephemeral_tidy_turn(
    session: Any,
    prompt: str,
    *,
    timeout_seconds: int = _TIDY_TURN_TIMEOUT_SECONDS,
) -> str:
    from ...api.agent_stream import get_managed_tailer_manager
    from ...models import AgentStreamEventType
    from .. import managed_chat
    from ..agent_stream.base import is_substantive_answer
    from ..workspace_manager import workspace_manager

    manager = get_managed_tailer_manager()
    call_id = f"dot-tidy-{session.id}"
    queue = await manager.subscribe_completion(session)
    try:
        await workspace_manager.send_chat_session_message(session.id, prompt, call_id=call_id)
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                await managed_chat.cancel(session, expected_turn_id=call_id)
                raise TimeoutError("Dot isolated tidy turn timed out")
            try:
                event = await asyncio.wait_for(queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                await managed_chat.cancel(session, expected_turn_id=call_id)
                raise TimeoutError("Dot isolated tidy turn timed out") from None
            if event.turn_id != call_id:
                continue
            if event.type == AgentStreamEventType.APPROVAL_REQUIRED:
                await manager.retire_external_turn(session, expected_turn_id=call_id)
                raise RuntimeError("Dot isolated tidy turn unexpectedly required approval")
            if event.type == AgentStreamEventType.ERROR:
                message = event.payload.get("message")
                if isinstance(message, str) and message.strip():
                    raise RuntimeError(f"Dot isolated tidy turn error: {message}")
                continue
            if event.type != AgentStreamEventType.TURN_COMPLETED:
                continue
            status_value = event.payload.get("status")
            if status_value not in (None, "completed", "success"):
                error_message = event.payload.get("error_message")
                raise RuntimeError(
                    error_message
                    if isinstance(error_message, str) and error_message
                    else f"Dot isolated tidy turn ended with status {status_value}"
                )
            final_text = event.payload.get("final_text")
            if isinstance(final_text, str) and is_substantive_answer(final_text):
                return final_text.strip()
            assistant_text = event.payload.get("assistant_text")
            if isinstance(assistant_text, str) and assistant_text.strip():
                return assistant_text.strip()
            return "[quiet]"
    finally:
        manager.unsubscribe_completion(session.id, queue)


async def default_tidy_model_caller(prompt: str) -> str:
    """Run one isolated Dot tidy turn in a disposable ephemeral background worker session."""
    from ...models import (
        EnsureWorkspaceAgentRequest,
        SessionKind,
        WorkspaceSessionRole,
    )
    from ..cross_reviewer import resolve_priority_target
    from ..workspace_manager import workspace_manager

    target = await resolve_priority_target("lightweight")
    if target is None:
        target = await resolve_priority_target("primary")
    if target is None:
        raise RuntimeError("No supported model provider available for isolated Dot tidy")
    agent_type, _model, _effort, launch_env = target
    from ..env_preset_resolver import split_priority_env

    launch_env, priority_preset = split_priority_env(launch_env)
    host_workspace_id = _resolve_tidy_host_workspace_id()
    request = EnsureWorkspaceAgentRequest(
        agent_type=agent_type,
        session_kind=SessionKind.CHAT,
        role=WorkspaceSessionRole.WORKER,
        title="Dot background tidy",
        solo_mode=True,
        reuse_existing=False,
        ephemeral=True,
        caller_owned_ephemeral=True,
        env=dict(launch_env),
        env_preset=priority_preset,
    )
    session = await workspace_manager.ensure_workspace_agent(
        host_workspace_id,
        request,
        bootstrap=False,
    )
    try:
        return await _run_ephemeral_tidy_turn(session, prompt)
    finally:
        await _shield_archive_tidy_session(host_workspace_id, session.id)
