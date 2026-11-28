"""Parent-Chat wakeup formatting and default runtime hooks for Hub subagents."""

from __future__ import annotations

from typing import Optional

from ..models import SessionKind
from ..models.subagent import Subagent, SubagentTurn

PARENT_WAKEUP_RESULT_MAX_CHARS = 12_000


def format_parent_wakeup_message(record: Subagent, turn: SubagentTurn) -> str:
    """Format a bounded wakeup turn delivered into the parent Chat inbox."""
    answer = turn.final_text or turn.error or "(No answer returned)"
    if len(answer) > PARENT_WAKEUP_RESULT_MAX_CHARS:
        answer = (
            answer[:PARENT_WAKEUP_RESULT_MAX_CHARS]
            + f"\n[Excerpt truncated; run claude-hub agent result {record.id} {turn.turn_id} for the full result.]"
        )
    return (
        "[Hub Sub-agent Result]\n"
        f"Subagent: {record.id}\nName: {record.name[:200]}\n"
        f"Provider/model: {record.agent_type.value}/{(record.model or 'default')[:200]}\n"
        f"Turn: {turn.turn_id}\nStatus: {turn.status.value}\n\n{answer}\n\n"
        "Integrate this result and continue the task or reply to the user."
    )


async def default_is_tab_busy(tab_id: str) -> bool:
    """Read-only probe of whether a native parent Chat currently has a turn in flight."""
    from ..api import agent_stream

    session = agent_stream._terminal_tab_stream_session(tab_id)
    manager = agent_stream._tab_tailer_manager
    if session is None or manager is None:
        return False
    tailer = manager.get_tailer(session.id)
    if tailer is None or tailer.native_transport is None:
        return False
    return await manager.turn_in_flight(session)


def has_running_hub_subagents(tab_id: str) -> bool:
    """Side-effect-free check for live Hub subagents owned by ``tab_id``."""
    if not tab_id:
        return False
    from . import subagents as subagents_module

    service = subagents_module._service
    if service is None:
        return False
    return bool(service.has_running_for_parent(tab_id))


async def default_notify_parent_tab(
    parent_tab_id: str,
    *,
    subagent_id: str,
    subagent_name: str,
    turn_id: str,
    source_tab_id: Optional[str],
    call_id: str,
    message: str,
    label: str,
) -> str:
    """Validate an active native parent Chat and enqueue a subagent-result wakeup."""
    from ..api import agent_stream
    from ..api.routes.agent_stream import messages
    from . import ttyd_manager
    from .subagents import SubagentError

    parent = ttyd_manager.get_tab(parent_tab_id)
    if parent is None:
        raise SubagentError(404, "Parent Chat no longer exists")
    if parent.archived:
        raise SubagentError(409, "Parent Chat is archived")
    session = agent_stream._terminal_tab_stream_session(parent_tab_id)
    if (
        parent.session_kind != SessionKind.CHAT
        or session is None
        or not agent_stream._is_chat_native(session)
    ):
        raise SubagentError(409, "Parent tab is not a native Chat")
    receipt = await messages.get_inbox().enqueue_subagent_result(
        parent_tab_id,
        subagent_id=subagent_id,
        subagent_name=subagent_name,
        turn_id=turn_id,
        source_tab_id=source_tab_id,
        call_id=call_id,
        message=message,
        label=label,
    )
    return receipt.message_id
