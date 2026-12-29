"""Live "child work changed" signal for a parent Chat tab.

A Chat that fans work out with ``claude-hub task run`` owns WorkspaceT asks
whose ``source.tab_id`` points back at it. The dock in the Chat pane renders
those Tasks from ``GET /api/tabs/{tab_id}/background-tasks``; polling that
query is the fallback, this module is the live path.

The Hub has no per-Task event bus the pane can subscribe to, so this module
keeps one monotonic revision per parent tab plus one lightweight digest per
Task. Every durable state write compares the digests and bumps the revision
of each tab whose own child work actually changed; the SSE endpoint streams
those revisions. A revision bump means "re-query the unified child-work
payload", never "here is the payload": the Task record stays the single
source of truth.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable
from typing import Any, AsyncGenerator, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# tab_id -> monotonic revision. Only ever grows, so a reconnecting client can
# resume from the revision it last saw without missing or replaying changes.
_revisions: Dict[str, int] = {}
# tab_id -> digest of the child work last announced for that tab.
_digests: Dict[str, str] = {}
# tab_id -> (loop, event) of every live stream waiting on that tab. A Chat can
# be open in several browser tabs at once, so one bump must wake all of them.
_Waiter = Tuple[asyncio.AbstractEventLoop, asyncio.Event]
_waiters: Dict[str, set[_Waiter]] = {}

_INITIATOR_CONTROL = "initiator"


def revision(tab_id: str) -> int:
    """Monotonic revision for ``tab_id`` (0 when nothing changed yet)."""
    return _revisions.get(tab_id, 0)


def reset_for_test() -> None:
    _revisions.clear()
    _digests.clear()
    _waiters.clear()


def _task_digest(task: Any) -> str:
    """Fields whose change alters the parent Chat's view of this child Task."""
    return "|".join(
        str(part)
        for part in (
            task.id,
            getattr(task.status, "value", task.status),
            getattr(task.updated_at, "isoformat", lambda: task.updated_at)(),
            task.review_cycle,
            task.execution_epoch,
            task.session_id,
            task.subagent_id,
            task.review_requested_at,
            task.review_completed_at,
            task.human_acceptance_requested_at,
            task.manual_aborted_at,
        )
    )


def _source_tab(task: Any) -> Optional[str]:
    source = getattr(task, "source", None)
    tab_id = getattr(source, "tab_id", None) if source is not None else None
    if not tab_id:
        return None
    control = getattr(task, "execution_control", None)
    if getattr(control, "value", control) == _INITIATOR_CONTROL:
        # Initiator Tasks are the Chat's own work, not child work it dispatched.
        return None
    return str(tab_id)


def record_tasks(tasks: Iterable[Any]) -> Dict[str, int]:
    """Recompute per-tab digests; bump the revision of every changed parent tab.

    Returns the tabs whose revision moved, so callers (and tests) can see what
    a durable write actually announced.
    """
    by_tab: Dict[str, list[str]] = {}
    for task in tasks:
        tab_id = _source_tab(task)
        if tab_id is None:
            continue
        by_tab.setdefault(tab_id, []).append(_task_digest(task))

    bumped: Dict[str, int] = {}
    for tab_id, digests in by_tab.items():
        digest = "|".join(sorted(digests))
        if _digests.get(tab_id) == digest:
            continue
        _digests[tab_id] = digest
        _revisions[tab_id] = _revisions.get(tab_id, 0) + 1
        bumped[tab_id] = _revisions[tab_id]
        _wake(tab_id)
    for tab_id in list(_digests):
        if tab_id not in by_tab:
            # The last child Task of this tab was deleted: announce it too.
            _digests.pop(tab_id, None)
            _revisions[tab_id] = _revisions.get(tab_id, 0) + 1
            bumped[tab_id] = _revisions[tab_id]
            _wake(tab_id)
    return bumped


def _register_waiter(tab_id: str, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
    _waiters.setdefault(tab_id, set()).add((loop, event))


def _unregister_waiter(tab_id: str, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
    waiters = _waiters.get(tab_id)
    if waiters is None:
        return
    waiters.discard((loop, event))
    if not waiters:
        _waiters.pop(tab_id, None)


def _wake(tab_id: str) -> None:
    waiters = _waiters.get(tab_id)
    if not waiters:
        return
    for loop, event in list(waiters):
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            # The stream's loop is already closed; drop that waiter here so a
            # later bump cannot fail on it again. Its generator's finally block
            # is the normal cleanup path.
            logger.debug("Child-work waiter loop closed tab_id=%s", tab_id)
            _unregister_waiter(tab_id, loop, event)


def _frame(event: str, payload: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


async def stream(
    tab_id: str,
    *,
    after_revision: int = 0,
    heartbeat: float = 20.0,
    lifetime: float = 600.0,
) -> AsyncGenerator[str, None]:
    """SSE frames for one parent Chat tab.

    Emits ``hello`` (the current revision) and one ``child-work`` frame per
    revision change after ``after_revision``. The server closes the stream
    after ``lifetime`` seconds so a stale EventSource cannot pin a request
    forever; the browser reconnects with its last revision.
    """
    loop = asyncio.get_running_loop()
    seen = max(0, after_revision)
    waiter = asyncio.Event()
    # Register before the first yield so a consumer that stops after `hello`
    # still runs the cleanup below instead of leaking a waiter.
    _register_waiter(tab_id, loop, waiter)
    try:
        yield "retry: 5000\n\n"
        yield _frame("hello", {"tab_id": tab_id, "revision": revision(tab_id)})
        deadline = loop.time() + max(0.05, lifetime)
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            current = revision(tab_id)
            if current != seen:
                seen = current
                yield _frame("child-work", {"tab_id": tab_id, "revision": seen})
                continue
            waiter.clear()
            # Re-read after clearing so a bump that landed while this frame was
            # produced is announced instead of dropped.
            if revision(tab_id) != seen:
                continue
            try:
                await asyncio.wait_for(waiter.wait(), timeout=min(heartbeat, remaining))
            except asyncio.TimeoutError:
                yield ": keep-alive\n\n"
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return
    finally:
        _unregister_waiter(tab_id, loop, waiter)
