"""Hub subagents: unified async execution engine with optional WorkspaceTask linkage.

``claude-hub agent run`` starts a native Chat tab for another agent. Plain
subagents stay lightweight (no WorkspaceTask, board entry, or review). When
delivery tracking, an isolated worktree, blind review, or human approval is
needed, the subagent binds to or creates a ``WorkspaceTask`` coordinated by
``subagent_task_lifecycle``.

Turns run in server-owned asyncio tasks, so a result survives the request or
CLI process that started it. Records use the shared SQLite store under the logical ``subagents.json`` key
(single backend owner via ``BackendInstanceLock``), committed off the event loop. A turn still ``running`` when the backend starts again is marked
failed, never left pending.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
)

from ..models import AgentType, SessionKind, TerminalTab
from ..models.schema_domains.runtime import REASONING_EFFORTS
from ..models.subagent import (
    SUBAGENT_ID_ENV,
    SUBAGENT_MAX_DEPTH,
    SUBAGENT_MAX_WAIT_SECONDS,
    SUBAGENT_TIMEOUT_RETENTION_SECONDS,
    TERMINAL_SUBAGENT_TURN_STATUSES,
    Subagent,
    SubagentCreate,
    SubagentExtendResponse,
    SubagentSalvageDigest,
    SubagentSteerResponse,
    SubagentTurn,
    SubagentTurnCreate,
    SubagentTurnStatus,
    utc_now,
)
from .agent_stream.providers.spec import all_specs
from .local_storage import read_document, write_document
from .subagent_parent_notify import (
    apply_parent_notification_terminal,
    auto_notify_parent_after_grace,
    default_is_tab_busy,
    default_notify_parent_tab,
    deliver_parent_notification,
    format_parent_wakeup_message,
    retire_collected_turn_notification,
)
from .subagent_salvage import collect_turn_salvage, format_timeout_error
from .subagent_task_lifecycle import (
    PreparedTaskFollowup,
    ReplacementTaskFence,
    _retire_pending_notifications_on_record,
)
from .subagent_task_lifecycle import accept_subagent_task as lifecycle_accept_subagent_task
from .subagent_task_lifecycle import (
    cancel_task_review_for_subagent,
    confirm_prepared_task_for_spawn,
    confirm_subagent_owns_working_task,
    confirm_task_followup_for_spawn,
    deliver_manual_task_wakeup,
    drain_post_finalization_followups,
    is_task_review_in_flight,
    on_subagent_closed,
    on_subagent_interrupted,
    on_subagent_turn_finished,
    prepare_task_for_subagent,
    prepare_task_for_subagent_followup,
    reconcile_subagent_task_processing_call_ids,
    reconcile_task_after_coordination_failure,
    recover_orphaned_subagent_tasks_on_startup,
    release_boundary_steer_call_ids,
    rollback_prepared_task,
    rollback_task_followup,
    should_exempt_parent_retirement,
    should_keep_open_for_linked_task,
)
from .subagent_timeout import (
    TurnDeadlineController,
    TurnProgressSnapshot,
    acknowledge_turn_escalation,
    build_budget_recorder,
    build_service_turn_controller,
    close_after_retention,
    deliver_parent_advisory,
    drain_queued_boundary_steer,
    extend_subagent_turn,
    format_parent_advisory_message,
    retire_parent_advisory,
    schedule_retention_reaper,
    steer_subagent_turn,
)
from .subagent_turn_ops import (
    _CANCEL_JOIN_SECONDS,
    _CHILD_CLOSE_WAIT_SECONDS,
    _FINAL_TEXT_MAX_CHARS,
    SubagentError,
    SubagentInteractionRequired,
    _bounded_text,
    _digest,
    _error_text,
    _interaction_error,
    _SubagentTurnOpsMixin,
    _turn_digest,
)

logger = logging.getLogger(__name__)

_STATE_VERSION = 1
# Bounds keep subagents.json small: the Chat tab holds the full history.
_TURNS_KEPT = 20  # per record, plus the first turn (create idempotency)
_CLOSED_RETENTION = timedelta(days=7)
_CLOSED_RETENTION_MAX = 500
# Trailing provider events (usage, transcript flush) can follow the completion
# event; archiving at once would cut them off.
_ARCHIVE_GRACE_SECONDS = 3.0

# Model and reasoning-effort env keys the native Chat transports read.
# Derived from the ProviderSpec registry; the primary effort key (the one a
# headless `agent run` writes) is each provider's first effort env key.
_MODEL_ENV_KEYS = {
    agent_type: spec.model_env_key
    for agent_type, spec in all_specs().items()
    if spec.model_env_key is not None
}
_EFFORT_ENV_KEYS = {
    agent_type: spec.effort_env_keys[0]
    for agent_type, spec in all_specs().items()
    if spec.effort_env_keys
}

SUBAGENT_PREAMBLE = (
    "You are a subagent invoked through Claude Hub by another agent. Do the task below "
    "yourself, in this conversation. Your final message is returned verbatim to the caller "
    "as your answer, so make it complete and self-contained. Ask a question only if you are "
    "truly blocked; nobody can answer interactive prompts."
)
_PREAMBLE_OPEN = "<claude_hub_subagent>"
_PREAMBLE_CLOSE = "</claude_hub_subagent>"
_DOT_PREF_HEADER = "User & project preferences (from Dot memory):"


def wrap_first_prompt(prompt: str, *, preferences: str = "") -> str:
    pref = preferences.strip()
    body = f"{SUBAGENT_PREAMBLE}\n\n{pref}" if pref else SUBAGENT_PREAMBLE
    return f"{_PREAMBLE_OPEN}\n{body}\n{_PREAMBLE_CLOSE}\n\n{prompt}"


# How long a parent close waits for a child close already in progress.


RunTurn = Callable[..., Awaitable[str]]
"""``run_turn(tab_id, text, turn_id, visible_text, timeout_seconds, *, deadline_controller=None)``.

Returns the turn's final text. Must cancel the provider turn itself before
raising ``TimeoutError``, retire it when the awaiting task is cancelled, and
raise ``SubagentInteractionRequired`` after retiring a turn that awaits input.
``deadline_controller`` carries the activity-aware budget; an implementation
that ignores it keeps the plain wall clock.
"""

SalvageCollector = Callable[
    [Subagent, SubagentTurn, "tuple[str, ...]"], Awaitable[SubagentSalvageDigest]
]
"""``collect_salvage(record, turn, stream_turn_ids) -> bounded digest``.

Read-only and must never raise: a missing stream or a slow working directory
degrades to a short explanation, never to a lost timeout report.
"""

# Resolved display-only Agent Workspace attribution for a new subagent tab.
WorkspaceAttribution = Tuple[str, str]
ResolveWorkspace = Callable[[Optional[TerminalTab], str], Optional[WorkspaceAttribution]]
"""``resolve_workspace(parent, cwd) -> (workspace_id, workspace_name) | None``.

Purely a grouping hint: the child stays a direct Chat (no workspace role, no
managed session). Returns ``None`` when no registered workspace matches.
"""


def _no_workspace_attribution(
    parent: Optional[TerminalTab], cwd: str
) -> Optional[WorkspaceAttribution]:
    return None


async def _tab_not_busy(tab_id: str) -> bool:
    return False


@dataclass
class SubagentRuntime:
    """Tab/Chat operations the service needs; tests substitute fakes."""

    create_tab: Callable[..., Awaitable[TerminalTab]]
    run_turn: RunTurn
    archive_tab: Callable[[str], Awaitable[Any]]
    get_tab: Callable[[str], Optional[TerminalTab]]
    list_tabs: Callable[[], Iterable[TerminalTab]]
    resolve_env: Callable[[Optional[str], Dict[str, str]], Dict[str, str]]
    resolve_workspace: ResolveWorkspace = _no_workspace_attribution
    detach_tab: Callable[[str], Optional[TerminalTab]] = lambda _tab_id: None
    delete_tab: Optional[Callable[[str], Awaitable[bool]]] = None
    is_tab_busy: Callable[[str], Awaitable[bool]] = _tab_not_busy
    notify_parent_tab: Optional[Callable[..., Awaitable[str]]] = None
    # Injected in tests; the default reads the subagent Chat's stream and cwd.
    collect_salvage: Optional[SalvageCollector] = None
    # Live in-flight steering, efficiency reset, and parent advisory channel hooks.
    nudge_tab: Optional[Callable[[str, str, str], Awaitable[bool]]] = None
    reset_efficiency: Optional[Callable[[str], None]] = None
    enqueue_parent_advisory: Optional[Callable[..., Awaitable[str]]] = None
    retire_parent_advisory: Optional[Callable[..., Awaitable[int]]] = None


def _create_digest(req: SubagentCreate) -> str:
    # Caller identity is context, not request content: a retry is the same call.
    return _digest(
        req.model_dump(
            mode="json",
            exclude={"call_id", "caller_tab_id", "caller_subagent_id"}
            | ({"notify_parent"} if req.notify_parent is None else set())
            | ({"fast"} if req.fast is None else set())
            | ({"tier"} if req.tier == "primary" else set())
            | ({"task_id"} if req.task_id is None else set())
            | ({"create_task"} if not req.create_task else set())
            | ({"task_title"} if req.task_title is None else set())
            | ({"task_goal"} if req.task_goal is None else set())
            | ({"task_worktree"} if not req.task_worktree else set())
            | ({"task_mode"} if req.task_mode is None else set())
            | ({"auto_accept_on_pass"} if req.auto_accept_on_pass is None else set()),
        )
    )


class SubagentService(_SubagentTurnOpsMixin):
    def __init__(
        self,
        path: Path,
        runtime: SubagentRuntime,
        *,
        archive_grace_seconds: float = _ARCHIVE_GRACE_SECONDS,
        notify_grace_seconds: float = 0.25,
        timeout_retention_seconds: float = SUBAGENT_TIMEOUT_RETENTION_SECONDS,
    ) -> None:
        self.path = path
        self.runtime = runtime
        self.archive_grace_seconds = archive_grace_seconds
        self.notify_grace_seconds = notify_grace_seconds
        # How long a timed-out subagent stays resumable before its tab is archived.
        self.timeout_retention_seconds = timeout_retention_seconds
        self._subagents: Dict[str, Subagent] = {}
        self._tasks: Dict[str, asyncio.Task[None]] = {}  # running turn_id -> task
        self._done: Dict[str, asyncio.Event] = {}  # turn_id -> completion event
        self._controllers: Dict[str, TurnDeadlineController] = {}  # running turn_id -> controller
        self._pending_boundary_steers: Dict[str, List[str]] = {}  # subagent_id -> queued msgs
        self._pending_boundary_steer_call_ids: Dict[str, List[Tuple[str, str]]] = {}
        self._pending_post_finalization_followups: Dict[
            str, List[Tuple[Any, str, str, Optional[str]]]
        ] = {}
        self._restarting_for_steer: set[str] = set()  # subagent_ids undergoing salvage restart
        self._finalizing_turns: Dict[str, str] = {}  # subagent_id -> turn_id in post-turn handoff
        self._creating_subagent_ids: set[str] = set()  # subagent_ids in create/publish window
        self._pending_durable_records: Dict[str, Subagent] = {}  # saved before publish
        self._pending_spawn_turns: set[str] = set()  # published turns awaiting _spawn()
        self._grace_close_tasks: Dict[str, asyncio.Task[Any]] = {}  # subagent_id -> delayed close
        self._result_polled_turns: set[str] = set()
        self._locks: Dict[str, List[Any]] = {}  # key -> [lock, holders+waiters]
        # Every task this service spawns (turns, closes), so stop() can join them.
        self._background: set[asyncio.Task[Any]] = set()
        # Compact lineage stubs retained when closed records are pruned.
        self._archived_lineage: Dict[str, Dict[str, Any]] = {}
        # Records whose close is in progress (claimed before the tab is archived).
        self._closing: set[str] = set()
        # Records currently being closed because their linked Task closed/aborted
        # (prevents re-entrant Task -> Subagent -> Task sync loops).
        self._task_sync_closing: set[str] = set()
        # Timed-out records waiting out their retention lease, keyed by id.
        self._retain_tasks: Dict[str, asyncio.Task[None]] = {}
        self._save_lock = asyncio.Lock()
        self._save_requested = 0
        self._save_written = 0
        self._shutting_down = False
        self._started = False
        self._remove_listener: Optional[Callable[[], None]] = None

    # ── persistence ──────────────────────────────────────────────────────

    def _load(self) -> None:
        try:
            payload = read_document(self.path)
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            # A corrupt result file must not block the backend; keep the bad
            # copy for diagnosis and start empty.
            logger.exception("Unreadable subagent state %s; starting empty", self.path)
            try:
                self.path.replace(self.path.with_suffix(f".corrupt-{uuid.uuid4().hex[:8]}"))
            except OSError:
                pass
            return
        raw_arch = payload.get("archived_lineage") if isinstance(payload, dict) else None
        if isinstance(raw_arch, dict):
            for k, v in raw_arch.items():
                if isinstance(k, str) and isinstance(v, dict):
                    self._archived_lineage[k] = dict(v)
        raw = payload.get("subagents") if isinstance(payload, dict) else None
        if not isinstance(raw, dict):
            return
        for key, value in raw.items():
            try:
                record = Subagent.model_validate(value)
            except Exception:
                logger.warning("Dropping malformed subagent record %s", key)
                continue
            self._subagents[record.id] = record
            self._archived_lineage.pop(record.id, None)

    async def _save(self, pending: Optional[Subagent] = None) -> None:
        """Persist all records (plus ``pending``, not yet published) atomically.

        Saves are serialized in call order and coalesced: a save whose state a
        later write already covered returns at once. The JSON is built on the
        loop (a consistent snapshot); the SQLite commit runs in a thread and
        are never abandoned midway, so a cancelled caller cannot let an older
        snapshot land after a newer one.
        """
        self._save_requested += 1
        generation = self._save_requested
        async with self._save_lock:
            if pending is None and self._save_written >= generation:
                return
            self._prune()
            covered = self._save_requested
            records = dict(self._pending_durable_records)
            records.update(self._subagents)
            if pending is not None:
                records[pending.id] = pending
            state: Dict[str, Any] = {
                "version": _STATE_VERSION,
                "subagents": {key: value.model_dump(mode="json") for key, value in records.items()},
            }
            if self._archived_lineage:
                state["archived_lineage"] = dict(self._archived_lineage)
            write = asyncio.ensure_future(asyncio.to_thread(self._write_state, state))
            cancellation: Optional[asyncio.CancelledError] = None
            while not write.done():
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError as exc:
                    cancellation = cancellation or exc
                except Exception:
                    break
            if pending is not None and not write.cancelled() and write.exception() is None:
                self._pending_durable_records[pending.id] = pending
            if cancellation is not None:
                raise cancellation
            write.result()
            if pending is None:
                self._save_written = max(self._save_written, covered)

    def _write_state(self, state: Dict[str, Any]) -> None:
        write_document(self.path, state)

    def _prune(self) -> None:
        for record in self._subagents.values():
            self._trim_turns(record)
        closed = sorted(
            (s for s in self._subagents.values() if s.closed),
            key=lambda s: s.closed_at or s.created_at,
            reverse=True,
        )
        cutoff = utc_now() - _CLOSED_RETENTION
        for index, record in enumerate(closed):
            if index >= _CLOSED_RETENTION_MAX or (record.closed_at or record.created_at) < cutoff:
                self._subagents.pop(record.id, None)
                inc = set(
                    "id name tab_id parent_tab_id caller_tab_id caller_subagent_id workspace_id task_id worktree_branch agent_type model depth created_at closed_at".split()
                )
                d = record.model_dump(mode="json", include=inc)
                d["call_id"] = getattr(record, "call_id", None) or next(
                    (t.call_id for t in record.turns if t.call_id), None
                )
                self._archived_lineage[record.id] = d

    @staticmethod
    def _trim_turns(record: Subagent) -> None:
        """Keep the first turn, the last ``_TURNS_KEPT`` and any running turn."""
        turns = record.turns
        if len(turns) <= _TURNS_KEPT + 1:
            return
        recent = {id(t) for t in turns[-_TURNS_KEPT:]}
        record.turns = [
            t
            for index, t in enumerate(turns)
            if index == 0 or id(t) in recent or t.status == SubagentTurnStatus.RUNNING
        ]

    # ── lifecycle ────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Load records, fail interrupted turns and close what no caller can use."""
        from .terminal_runtime.retirement_listeners import add_tab_retired_listener

        self._shutting_down = False
        await asyncio.to_thread(self._load)
        interrupted: set[str] = set()
        reconciled_notify = False
        now = utc_now()
        for record in self._subagents.values():
            for turn in record.turns:
                if turn.status == SubagentTurnStatus.RUNNING:
                    turn.status = SubagentTurnStatus.FAILED
                    turn.error = "Claude Hub restarted before this subagent turn finished"
                    turn.completed_at = now
                    interrupted.add(record.id)
                if turn.parent_notify_status == "pending":
                    parent_tab = (
                        self.runtime.get_tab(record.parent_tab_id) if record.parent_tab_id else None
                    )
                    if (
                        record.parent_tab_id
                        and (parent_tab is None or parent_tab.archived)
                        and should_exempt_parent_retirement(record)
                    ):
                        turn.parent_notify_status = "skipped"
                        turn.parent_notify_error = "Parent Chat is archived or deleted"
                    else:
                        turn.parent_notify_status = "failed"
                        turn.parent_notify_error = (
                            "Claude Hub restarted before delivering the result to the parent Chat"
                        )
                    reconciled_notify = True
                elif (
                    turn.parent_notify_status == "failed"
                    and turn.parent_notify_error == "Parent notification cancelled"
                ):
                    turn.parent_notify_status = "skipped"
                    turn.parent_notify_error = None
                    reconciled_notify = True
        if interrupted or reconciled_notify:
            await self._save()
        # Recover any sessionless task processing_call_ids from durable turn history,
        # and reconcile linked WorkspaceTasks that are still active (QUEUED/WORKING) after a
        # restart — covers crashes both mid-turn and mid-finalization (git collection).
        for rec in list(self._subagents.values()):
            if rec.task_id:
                await reconcile_subagent_task_processing_call_ids(rec)
            if rec.task_id and not rec.closed:
                await on_subagent_interrupted(
                    rec,
                    reason="Claude Hub restarted before linked subagent turn finished",
                )
        self._remove_listener = add_tab_retired_listener(self._on_tab_retired)
        self._started = True
        await recover_orphaned_subagent_tasks_on_startup(self)
        await self.purge_by_name_prefix("Patrol triage: ")
        known_tabs = {s.tab_id: s for s in self._subagents.values() if s.tab_id}
        # Retirements while the backend was down produced no notification.
        for record in list(self._subagents.values()):
            if record.closed:
                continue
            parent = record.parent_tab_id and self.runtime.get_tab(record.parent_tab_id)
            own = record.tab_id and self.runtime.get_tab(record.tab_id)
            if record.parent_tab_id and (not parent or parent.archived):
                if not should_exempt_parent_retirement(record):
                    await self._close(record, "parent tab archived or deleted")
                    continue
                if await self._mark_pending_notify_skipped_for_retired_parent(record):
                    await self._save()
            if not own or own.archived:
                await self._close(record, "subagent tab archived or deleted")
            elif own.subagent_id != record.id:
                # Restored by the user as an ordinary Chat; _close keeps the tab.
                await self._close(record, "subagent tab detached")
            elif not record.keep and not should_keep_open_for_linked_task(record):
                if (
                    record.id not in interrupted
                    and record.retain_until is not None
                    and record.turns
                    and record.turns[-1].status == SubagentTurnStatus.TIMEOUT
                ):
                    if record.retain_until > utc_now():
                        # Still resumable: keep the Chat and its lease alive.
                        schedule_retention_reaper(self, record, record.turns[-1].turn_id)
                        continue
                    record.retain_until = None
                    await self._close(record, "turn timed out and was not resumed")
                    continue
                reason = "Claude Hub restarted" if record.id in interrupted else "turn finished"
                await self._close(record, reason)
        # A crash between tab creation and record update can leave a tab that
        # no record owns; archive it (history stays restorable).
        for tab in list(self.runtime.list_tabs()):
            if (tab.subagent_id or tab.parent_tab_id) and not tab.archived:
                owner = known_tabs.get(tab.id) or (
                    self._subagents.get(tab.subagent_id) if tab.subagent_id else None
                )
                if owner is None or owner.closed or owner.tab_id != tab.id:
                    await self._archive_tab(tab.id)

    async def stop(self) -> None:
        """Cancel and join every turn and pending close this service started.

        A non-kept subagent whose close was still pending is closed by the next
        start's reconciliation.
        """
        self._shutting_down = True
        self._started = False
        if self._remove_listener is not None:
            self._remove_listener()
            self._remove_listener = None
        tasks = list(self._background)
        for task in tasks:
            task.cancel()
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=_CANCEL_JOIN_SECONDS)
            if pending:
                logger.warning("%d subagent task(s) did not stop in time", len(pending))
        # Release any volatile queued boundary steer call_ids back to pending.
        discarded_pairs: List[Tuple[str, str]] = []
        for pairs in self._pending_boundary_steer_call_ids.values():
            discarded_pairs.extend(pairs)
        self._pending_boundary_steer_call_ids.clear()
        self._pending_boundary_steers.clear()
        self._pending_post_finalization_followups.clear()
        self._grace_close_tasks.clear()
        self._pending_spawn_turns.clear()
        if discarded_pairs:
            await release_boundary_steer_call_ids(discarded_pairs)
        # Reconcile any interrupted turns (including turns cancelled before coroutine entry)
        # and any open task-linked subagents whose linked Task is still WORKING/QUEUED.
        shutdown_now = utc_now()
        for record in list(self._subagents.values()):
            for turn in record.turns:
                if turn.status == SubagentTurnStatus.RUNNING:
                    t_task = self._tasks.get(turn.turn_id)
                    if t_task is None or t_task.done():
                        turn.status = SubagentTurnStatus.FAILED
                        turn.error = "Claude Hub shut down before this subagent turn finished"
                        turn.completed_at = shutdown_now
                        self._tasks.pop(turn.turn_id, None)
                        self._controllers.pop(turn.turn_id, None)
                        ev = self._done.pop(turn.turn_id, None)
                        if ev is not None:
                            ev.set()
            if record.task_id and not record.closed:
                try:
                    await on_subagent_interrupted(
                        record,
                        reason="Claude Hub shut down before linked subagent turn finished",
                    )
                except Exception:
                    logger.exception(
                        "Failed to reconcile linked task %s on shutdown", record.task_id
                    )
        # A turn cancelled mid-save re-raises before its result is known to be
        # covered; one last save makes sure a just-finished result is on disk.
        try:
            await self._save()
        except Exception:
            logger.exception("Failed to persist subagent state on shutdown")

    # ── queries ──────────────────────────────────────────────────────────

    def has_running_for_parent(self, parent_tab_id: str) -> bool:
        if not self._tasks or not parent_tab_id:
            return False
        return any(
            not record.closed
            and record.parent_tab_id == parent_tab_id
            and any(
                turn.status == SubagentTurnStatus.RUNNING and turn.turn_id in self._tasks
                for turn in record.turns
            )
            for record in self._subagents.values()
        )

    def get(self, subagent_id: str) -> Subagent:
        record = self._subagents.get(subagent_id)
        if record is None:
            raise SubagentError(404, f"Subagent {subagent_id} not found")
        return record

    def list_subagents(
        self, *, parent_tab_id: Optional[str] = None, include_closed: bool = False
    ) -> List[Subagent]:
        rows = [
            s
            for s in self._subagents.values()
            if (parent_tab_id is None or s.parent_tab_id == parent_tab_id)
            and (include_closed or not s.closed)
        ]
        rows.sort(key=lambda s: s.created_at, reverse=True)
        return rows

    @staticmethod
    def _turn(record: Subagent, turn_id: Optional[str]) -> SubagentTurn:
        if not record.turns:
            raise SubagentError(404, f"Subagent {record.id} has no turns")
        if turn_id is None:
            return record.turns[-1]
        for turn in record.turns:
            if turn.turn_id == turn_id:
                return turn
        raise SubagentError(404, f"Turn {turn_id} not found on subagent {record.id}")

    async def wait_turn(
        self,
        subagent_id: str,
        turn_id: Optional[str],
        wait_seconds: float = 0.0,
        *,
        collect: bool = True,
    ) -> Tuple[Subagent, SubagentTurn]:
        record = self.get(subagent_id)
        turn = self._turn(record, turn_id)
        was_terminal = turn.status in TERMINAL_SUBAGENT_TURN_STATUSES
        wait = min(max(wait_seconds, 0.0), SUBAGENT_MAX_WAIT_SECONDS)
        if collect and (turn_id is None or wait == 0.0):
            self._result_polled_turns.add(turn.turn_id)
        if turn.status == SubagentTurnStatus.RUNNING and wait > 0:
            event = self._done.get(turn.turn_id)
            if event is not None:
                try:
                    await asyncio.wait_for(event.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
        if collect and turn.status in TERMINAL_SUBAGENT_TURN_STATUSES:
            direct_result_poll = (
                turn_id is None
                or (was_terminal and wait == 0.0)
                or (turn.turn_id in self._result_polled_turns)
            )
            self._result_polled_turns.discard(turn.turn_id)
            dirty = False
            if turn.caller_collected_at is None:
                turn.caller_collected_at = utc_now()
                dirty = True
            if not record.task_id and (
                await retire_collected_turn_notification(
                    self,
                    record,
                    turn,
                    direct_result_poll=direct_result_poll,
                )
            ):
                dirty = True
            if dirty:
                await self._save()
        return self.get(subagent_id), turn

    # ── mutations ────────────────────────────────────────────────────────

    @asynccontextmanager
    async def _keyed(self, key: str) -> AsyncIterator[None]:
        """Serialize one key; entries are dropped when nobody holds or awaits them."""
        entry = self._locks.get(key)
        if entry is None:
            entry = self._locks[key] = [asyncio.Lock(), 0]
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                self._locks.pop(key, None)

    def _require_running_service(self) -> None:
        if self._shutting_down or not self._started:
            raise SubagentError(503, "Subagents are unavailable while Claude Hub starts or stops")

    async def _resolve_subagent_defaults(
        self, req: SubagentCreate
    ) -> Tuple[AgentType, Optional[str], Optional[str], Dict[str, str]]:
        from .subagent_defaults import resolve_subagent_target_defaults

        return await resolve_subagent_target_defaults(
            req,
            resolve_env=self.runtime.resolve_env,
            error_cls=SubagentError,
        )

    def _launch_env(
        self,
        req: SubagentCreate,
        *,
        agent_type: AgentType,
        model: Optional[str],
        effort: Optional[str],
        base_env: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        if agent_type == AgentType.TERMINAL:
            raise SubagentError(400, "agent_type must be a Chat provider, not terminal")
        if base_env is not None:
            env = dict(base_env)
        else:
            try:
                env = self.runtime.resolve_env(req.env_preset, dict(req.env))
            except ValueError as exc:
                raise SubagentError(400, str(exc)) from exc
        if model:
            env[_MODEL_ENV_KEYS[agent_type]] = model.strip()
        if effort:
            cleaned_effort = effort.strip().lower()
            key = _EFFORT_ENV_KEYS.get(agent_type)
            if key is None:
                raise SubagentError(
                    400,
                    f"{agent_type.value} Chat has no separate reasoning-effort setting; "
                    "choose a model variant instead",
                )
            if cleaned_effort not in REASONING_EFFORTS:
                raise SubagentError(
                    400, f"effort must be one of {', '.join(sorted(REASONING_EFFORTS))}"
                )
            env[key] = cleaned_effort
        from .agent_stream.providers.model_options import apply_provider_fast_env

        apply_provider_fast_env(agent_type, env, model=model, fast=req.fast)
        return env

    def _resolve_caller(self, req: SubagentCreate) -> Optional[TerminalTab]:
        """The Chat tab asking for a subagent, as far as the server knows it.

        The tab record wins over the caller-supplied subagent id: a tab the
        user restored as an ordinary Chat is no longer a subagent.
        """
        if req.caller_tab_id:
            tab = self.runtime.get_tab(req.caller_tab_id)
            if tab is not None:
                return tab
        if req.caller_subagent_id:
            record = self._subagents.get(req.caller_subagent_id)
            tab = self.runtime.get_tab(record.tab_id) if record and record.tab_id else None
            if record is None or record.closed or tab is None:
                raise SubagentError(
                    409,
                    f"Calling subagent {req.caller_subagent_id} is closed or unknown; "
                    "it cannot start another subagent.",
                )
            return tab
        return None

    def _check_depth(self, tab: TerminalTab) -> None:
        depth = self._subagent_depth(tab)
        if depth >= SUBAGENT_MAX_DEPTH:
            raise SubagentError(
                400,
                f"Subagent nesting limit reached: tab {tab.id} is already a "
                f"depth-{depth} subagent (max depth {SUBAGENT_MAX_DEPTH}). "
                "Do this work yourself instead of starting another subagent.",
            )

    def _resolve_parent(self, req: SubagentCreate) -> Optional[TerminalTab]:
        caller = self._resolve_caller(req)
        if caller is not None and caller.subagent_id:
            # A subagent's subagents always hang off its own Chat, so depth is
            # counted and its close cascades whatever the request names.
            self._check_depth(caller)
            if not req.parent_tab_id:
                raise SubagentError(
                    400,
                    f"A subagent cannot start an unlinked subagent (--no-parent); its "
                    f"subagents are linked to its own Chat (tab {caller.id}).",
                )
            if caller.archived:
                raise SubagentError(409, f"Calling subagent tab {caller.id} is archived")
            if req.parent_tab_id != caller.id:
                logger.info(
                    "Subagent tab %s asked for parent %s; linking to the caller instead",
                    caller.id,
                    req.parent_tab_id,
                )
            return caller
        if not req.parent_tab_id:
            return None
        parent = self.runtime.get_tab(req.parent_tab_id)
        if parent is None:
            raise SubagentError(404, f"Parent tab {req.parent_tab_id} not found")
        if parent.archived:
            raise SubagentError(409, f"Parent tab {req.parent_tab_id} is archived")
        self._check_depth(parent)
        return parent

    def _subagent_depth(self, tab: TerminalTab) -> int:
        """How many subagent links lead from ``tab`` up to an ordinary Chat."""
        depth = 0
        seen: set[str] = set()
        current: Optional[TerminalTab] = tab
        while current is not None and current.subagent_id and current.id not in seen:
            seen.add(current.id)
            depth += 1
            parent_id = current.parent_tab_id
            current = self.runtime.get_tab(parent_id) if parent_id else None
        return depth

    @staticmethod
    def _resolve_cwd(req: SubagentCreate, parent: Optional[TerminalTab]) -> str:
        cwd = req.cwd or (parent.cwd if parent is not None else None)
        if not cwd:
            raise SubagentError(400, "cwd is required when no parent tab supplies one")
        cwd = os.path.expanduser(cwd)
        if not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise SubagentError(400, f"cwd must be an existing absolute directory: {cwd}")
        return cwd

    def _resolve_attribution(
        self, parent: Optional[TerminalTab], cwd: str
    ) -> Optional[WorkspaceAttribution]:
        """Display-only workspace grouping for the child tab; never blocks spawn."""
        try:
            return self.runtime.resolve_workspace(parent, cwd)
        except Exception:
            logger.exception("Subagent workspace attribution failed for cwd %s", cwd)
            return None

    async def create(
        self,
        req: SubagentCreate,
        *,
        created_by: Optional[str] = None,
        _replacement_fence: Optional[ReplacementTaskFence] = None,
    ) -> Tuple[Subagent, SubagentTurn]:
        self._require_running_service()
        digest = _create_digest(req)
        if req.call_id is None:
            return await self._create_locked(
                req, digest, created_by, replacement_fence=_replacement_fence
            )
        async with self._keyed(f"create:{req.call_id}"):
            for record in self._subagents.values():
                if record.call_id == req.call_id:
                    if record.request_digest != digest:
                        raise SubagentError(
                            409,
                            f"call_id {req.call_id} was already used with a different request",
                        )
                    return record, record.turns[0]
            return await self._create_locked(
                req, digest, created_by, replacement_fence=_replacement_fence
            )

    async def _create_locked(
        self,
        req: SubagentCreate,
        digest: str,
        created_by: Optional[str],
        *,
        replacement_fence: Optional[ReplacementTaskFence] = None,
    ) -> Tuple[Subagent, SubagentTurn]:
        from .cross_reviewer import extract_resolved_fast

        agent_type, model, effort, base_env = await self._resolve_subagent_defaults(req)
        from .env_preset_resolver import split_priority_env

        base_env, priority_preset = split_priority_env(base_env, req.env_preset)
        effective_env_preset = req.env_preset or priority_preset
        env = self._launch_env(
            req, agent_type=agent_type, model=model, effort=effort, base_env=base_env
        )
        effective_fast = (
            req.fast
            if req.fast is not None
            else (True if extract_resolved_fast(agent_type, model, env) else None)
        )
        parent = self._resolve_parent(req)
        cwd = self._resolve_cwd(req, parent)
        attribution = self._resolve_attribution(parent, cwd)
        # Unless the caller chooses, a subagent follows its parent's approval
        # policy; without a parent nobody could approve, so it runs solo.
        if req.solo_mode is not None:
            solo_mode = req.solo_mode
        elif agent_type == AgentType.ANTIGRAVITY:
            solo_mode = (
                parent.solo_mode
                if parent is not None
                and parent.agent_type not in {AgentType.TERMINAL, AgentType.MASO}
                else True
            )
        else:
            solo_mode = parent.solo_mode if parent is not None else True
        subagent_id = f"sa-{uuid.uuid4().hex[:12]}"
        env[SUBAGENT_ID_ENV] = subagent_id
        parent_id = parent.id if parent is not None else None
        self._creating_subagent_ids.add(subagent_id)
        published_record = False
        try:
            prepared_task = await prepare_task_for_subagent(
                req,
                subagent_id=subagent_id,
                parent=parent,
                cwd=cwd,
                agent_type=agent_type,
                model=model,
                effort=effort,
                fast=effective_fast,
                attribution=attribution,
                env_preset=effective_env_preset,
                error_cls=SubagentError,
                active_subagents=self._subagents,
                replacement_fence=replacement_fence,
            )
            effective_cwd = prepared_task.effective_cwd if prepared_task is not None else cwd
            workspace_id = (
                prepared_task.workspace_id
                if prepared_task is not None
                else (attribution[0] if attribution else None)
            )
            workspace_name = (
                prepared_task.workspace_name
                if prepared_task is not None
                else (attribution[1] if attribution else None)
            )
            first_line = req.prompt.strip().splitlines()[0][:60]
            name = req.name or f"{agent_type.value} subagent: {first_line}"
            record = Subagent(
                id=subagent_id,
                parent_tab_id=parent_id,
                agent_type=agent_type,
                tier=req.tier or "primary",
                model=model,
                effort=effort,
                fast=effective_fast,
                cwd=effective_cwd,
                env_preset=effective_env_preset,
                name=name,
                keep=req.keep,
                notify_parent=req.notify_parent or "auto",
                solo_mode=solo_mode,
                created_at=utc_now(),
                created_by=created_by,
                call_id=req.call_id,
                request_digest=digest,
                task_id=prepared_task.task_id if prepared_task is not None else None,
                task_execution_epoch=(
                    prepared_task.reserved_execution_epoch if prepared_task is not None else None
                ),
                workspace_id=workspace_id,
                workspace_name=workspace_name,
                worktree_path=prepared_task.worktree_path if prepared_task is not None else None,
                worktree_branch=(
                    prepared_task.worktree_branch if prepared_task is not None else None
                ),
            )
            try:
                tab = await self.runtime.create_tab(
                    name=name,
                    cwd=effective_cwd,
                    solo_mode=solo_mode,
                    agent_type=agent_type,
                    session_kind=SessionKind.CHAT,
                    env=env,
                    parent_tab_id=parent_id,
                    subagent_id=subagent_id,
                    workspace_id=workspace_id,
                    workspace_name=workspace_name,
                )
            except SubagentError:
                await asyncio.shield(rollback_prepared_task(prepared_task, subagent_id=subagent_id))
                raise
            except ValueError as exc:
                await asyncio.shield(rollback_prepared_task(prepared_task, subagent_id=subagent_id))
                raise SubagentError(400, str(exc)) from exc
            except BaseException:
                await asyncio.shield(rollback_prepared_task(prepared_task, subagent_id=subagent_id))
                raise
            record.tab_id = tab.id
            save_attempted = False
            try:
                # The parent may have been retired while the tab was starting.
                # Task-linked subagents detach gracefully instead of aborting.
                current = parent_id and self.runtime.get_tab(parent_id)
                if (
                    parent_id
                    and (not current or current.archived)
                    and not should_exempt_parent_retirement(record)
                ):
                    raise SubagentError(409, f"Parent tab {parent_id} was closed")
                turn = self._new_turn(req.call_id, req.timeout_seconds, digest)
                turn.notify_parent = req.notify_parent or record.notify_parent
                if prepared_task is not None:
                    turn.task_review_cycle = prepared_task.reserved_review_cycle
                record.turns.append(turn)
                # Durable first, then visible: a record that was never saved must
                # not look running in memory (nor be returned to a call_id retry).
                save_attempted = True
                try:
                    await self._save(pending=record)
                except (OSError, ValueError, TypeError) as exc:
                    save_attempted = False
                    logger.exception("Failed to persist new subagent %s", record.id)
                    raise SubagentError(
                        503,
                        f"Could not record subagent state ({exc}); its Chat tab was archived and "
                        "nothing ran. Retry with the same call_id.",
                    ) from exc
            except BaseException:
                self._pending_durable_records.pop(record.id, None)
                await asyncio.shield(self._archive_tab(tab.id))
                await asyncio.shield(rollback_prepared_task(prepared_task, subagent_id=subagent_id))
                if save_attempted:
                    # _save() shields its threaded write before re-raising CancelledError;
                    # always rewrite clean state so no phantom unpublished record remains on disk.
                    try:
                        await asyncio.shield(self._save())
                    except Exception:
                        logger.exception("Failed to drop unpublished subagent %s", record.id)
                raise
            # Revalidate shutdown and the Task reservation immediately before publication and spawn.
            # Wrap confirmation in cancellation-safe cleanup so cancellation during confirmation
            # archives the unpublished tab, rolls back the Task, and drops the unpublished record.
            try:
                if self._shutting_down:
                    raise SubagentError(
                        503,
                        "Claude Hub is shutting down; the subagent's Chat tab was archived and "
                        "nothing ran. Retry with the same call_id after it restarts.",
                    )
                if prepared_task is not None and not await confirm_prepared_task_for_spawn(
                    prepared_task, record.id
                ):
                    raise SubagentError(
                        409,
                        f"Linked WorkspaceTask {prepared_task.task_id} was aborted or reassigned "
                        "before the subagent started.",
                    )
                # Final synchronous check after the last await: zero gap before publish + _spawn().
                if self._shutting_down or record.id in self._closing:
                    raise SubagentError(
                        503,
                        "Claude Hub is shutting down; the subagent's Chat tab was archived and "
                        "nothing ran. Retry with the same call_id after it restarts.",
                    )
            except BaseException:
                self._pending_durable_records.pop(record.id, None)
                await asyncio.shield(self._archive_tab(tab.id))
                await asyncio.shield(rollback_prepared_task(prepared_task, subagent_id=subagent_id))
                try:
                    await asyncio.shield(self._save())  # drop the never-published record from disk
                except Exception:
                    logger.exception("Failed to drop unpublished subagent %s", record.id)
                raise
            pref_block = ""
            if _DOT_PREF_HEADER not in req.prompt:
                from .dot.context import recall_worker_preferences

                ws_id = workspace_id or ""
                ws_name = workspace_name or Path(effective_cwd).name
                pref_block = recall_worker_preferences(
                    ws_id,
                    ws_name,
                    req.prompt,
                    writable=True,
                )
            self._subagents[record.id] = record
            self._pending_durable_records.pop(record.id, None)
            published_record = True
            self._spawn(
                record,
                turn,
                wrap_first_prompt(req.prompt, preferences=pref_block),
                req.prompt,
            )
        finally:
            self._creating_subagent_ids.discard(subagent_id)
            self._pending_durable_records.pop(subagent_id, None)
            if not published_record:
                # Creation aborted/rolled back: drop buffered follow-ups (call_id stays pending).
                self._pending_post_finalization_followups.pop(subagent_id, None)
        deferred_on_create = self._pending_post_finalization_followups.pop(record.id, [])
        if deferred_on_create and not self._shutting_down and not record.closed:
            self._track(
                drain_post_finalization_followups(deferred_on_create),
                f"subagent-post-create-followup-{record.id}",
            )
        # A parent retired during the save found no published record to close.
        # Task-linked subagents survive parent retirement and detach cleanly.
        current = parent_id and self.runtime.get_tab(parent_id)
        if parent_id and (not current or current.archived):
            if should_exempt_parent_retirement(record):
                logger.info(
                    "Detaching new subagent %s from retired parent tab %s (active task %s)",
                    record.id,
                    parent_id,
                    record.task_id,
                )
            else:
                self._track(
                    self._close(record, "parent tab archived or deleted"),
                    f"subagent-close-{record.id}",
                )
        return record, turn

    # ── internals ────────────────────────────────────────────────────────

    @staticmethod
    def _new_turn(call_id: Optional[str], timeout_seconds: float, digest: str) -> SubagentTurn:
        return SubagentTurn(
            turn_id=f"subagent-turn-{uuid.uuid4().hex}",
            call_id=call_id,
            status=SubagentTurnStatus.RUNNING,
            started_at=utc_now(),
            timeout_seconds=timeout_seconds,
            initial_timeout_seconds=timeout_seconds,
            request_digest=digest,
        )

    def _track(self, coro: Awaitable[Any], name: str) -> "asyncio.Task[Any]":
        task: asyncio.Task[Any] = asyncio.ensure_future(coro)
        task.set_name(name)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    _budget_recorder = staticmethod(build_budget_recorder)

    def _build_turn_controller(
        self, record: Subagent, turn: SubagentTurn
    ) -> TurnDeadlineController:
        return build_service_turn_controller(self, record, turn)

    def _spawn(self, record: Subagent, turn: SubagentTurn, text: str, visible: str) -> None:
        self._done[turn.turn_id] = asyncio.Event()
        controller = self._build_turn_controller(record, turn)
        self._controllers[turn.turn_id] = controller
        self._tasks[turn.turn_id] = self._track(
            self._execute(record, turn, text, visible, controller=controller),
            f"subagent-{record.id}-{turn.turn_id}",
        )

    @staticmethod
    def _format_parent_advisory_message(
        record: Subagent,
        turn: SubagentTurn,
        advisory_kind: str,
        reason: str,
        progress: TurnProgressSnapshot,
    ) -> str:
        return format_parent_advisory_message(record, turn, advisory_kind, reason, progress)

    async def _deliver_parent_advisory(
        self,
        record: Subagent,
        turn: SubagentTurn,
        advisory_kind: str,
        reason: str,
        progress: TurnProgressSnapshot,
    ) -> Optional[str]:
        return await deliver_parent_advisory(self, record, turn, advisory_kind, reason, progress)

    async def _retire_parent_advisory(
        self,
        record: Subagent,
        turn: SubagentTurn,
        *,
        reason: str = "recovered",
    ) -> int:
        return await retire_parent_advisory(self, record, turn, reason=reason)


def is_terminal(status: SubagentTurnStatus) -> bool:
    return status in TERMINAL_SUBAGENT_TURN_STATUSES


def subagent_state_path() -> Path:
    from .runtime_isolation import resolve_runtime_home

    return resolve_runtime_home() / "subagents.json"


def _resolve_subagent_workspace(
    parent: Optional[TerminalTab], cwd: str
) -> Optional[WorkspaceAttribution]:
    """Production ResolveWorkspace: parent workspace first, cwd lookup fallback."""
    from .subagent_defaults import resolve_subagent_workspace_attribution

    return resolve_subagent_workspace_attribution(parent, cwd)


def _default_runtime() -> SubagentRuntime:
    from typing import cast

    from .subagent_defaults import build_default_subagent_runtime

    return cast(
        SubagentRuntime,
        build_default_subagent_runtime(
            runtime_cls=SubagentRuntime,
            interaction_error_cls=SubagentInteractionRequired,
            resolve_workspace=_resolve_subagent_workspace,
            is_tab_busy=default_is_tab_busy,
            notify_parent_tab=default_notify_parent_tab,
        ),
    )


_service: Optional[SubagentService] = None


def get_subagent_service() -> SubagentService:
    global _service
    if _service is None:
        _service = SubagentService(subagent_state_path(), _default_runtime())
    return _service


def set_subagent_service(service: Optional[SubagentService]) -> None:
    """Test seam: install (or clear) the process-wide service."""
    global _service
    _service = service
