"""Hub subagents: one native Chat tab per subagent, one durable result per turn.

``claude-hub agent run`` asks another provider for help the way a native
subagent would: one call that returns the final answer. This service owns only
the small record that maps a subagent to its Chat tab and each turn to its
result. Delivery reuses the external-conversation adapter
(``dispatch_tab_chat_and_wait``) and lifecycle reuses ordinary tab archive.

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
from .subagent_salvage import collect_turn_salvage, format_timeout_error, render_salvage
from .subagent_timeout import (
    TurnDeadlineController,
    TurnProgressSnapshot,
    build_deadline_controller,
    close_after_retention,
    schedule_retention_reaper,
)

logger = logging.getLogger(__name__)

_STATE_VERSION = 1
# Bounds keep subagents.json small: the Chat tab holds the full history.
_FINAL_TEXT_MAX_CHARS = 64_000
_TURNS_KEPT = 20  # per record, plus the first turn (create idempotency)
_CLOSED_RETENTION = timedelta(days=7)
_CLOSED_RETENTION_MAX = 500
_CANCEL_JOIN_SECONDS = 30.0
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
_CHILD_CLOSE_WAIT_SECONDS = 10.0


class SubagentError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class SubagentInteractionRequired(RuntimeError):
    """The provider turn stopped for an approval or question nobody can answer."""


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


def _digest(payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _create_digest(req: SubagentCreate) -> str:
    # Caller identity is context, not request content: a retry is the same call.
    return _digest(
        req.model_dump(
            mode="json",
            exclude={"call_id", "caller_tab_id", "caller_subagent_id"}
            | ({"notify_parent"} if req.notify_parent is None else set())
            | ({"fast"} if req.fast is None else set())
            | ({"tier"} if req.tier == "primary" else set()),
        )
    )


def _turn_digest(req: SubagentTurnCreate) -> str:
    return _digest(
        req.model_dump(
            mode="json",
            exclude={"call_id"} | ({"notify_parent"} if req.notify_parent is None else set()),
        )
    )


def _error_text(exc: BaseException) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, str) and detail:
        return detail
    return str(exc) or type(exc).__name__


def _bounded_text(text: str) -> Tuple[str, bool]:
    if len(text) <= _FINAL_TEXT_MAX_CHARS:
        return text, False
    return (
        text[:_FINAL_TEXT_MAX_CHARS]
        + f"\n[... truncated by Claude Hub after {_FINAL_TEXT_MAX_CHARS} characters; "
        "open the subagent's Chat tab for the rest]",
        True,
    )


def _interaction_error(record: Subagent) -> str:
    where = f"its Chat (tab {record.tab_id}) in Web Chat"
    if record.solo_mode:
        hint = "Make the prompt self-contained, or re-run with --keep and answer in " + where + "."
    else:
        hint = (
            "Approvals are on (solo mode off, as inherited from the parent Chat or set with "
            "--no-solo). Re-run with --solo to skip approvals, or with --keep and approve in "
            + where
            + "."
        )
    return (
        "The subagent stopped for an approval or a question that `agent run` cannot answer; "
        "the turn was retired. " + hint
    )


class SubagentService:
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
        self._restarting_for_steer: set[str] = set()  # subagent_ids undergoing salvage restart
        self._result_polled_turns: set[str] = set()
        self._locks: Dict[str, List[Any]] = {}  # key -> [lock, holders+waiters]
        # Every task this service spawns (turns, closes), so stop() can join them.
        self._background: set[asyncio.Task[Any]] = set()
        # Compact lineage stubs retained when closed records are pruned.
        self._archived_lineage: Dict[str, Dict[str, Any]] = {}
        # Records whose close is in progress (claimed before the tab is archived).
        self._closing: set[str] = set()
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
            records = dict(self._subagents)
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
                    "id name tab_id parent_tab_id caller_tab_id caller_subagent_id workspace_id agent_type model depth created_at closed_at".split()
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
        self._remove_listener = add_tab_retired_listener(self._on_tab_retired)
        self._started = True
        await self.purge_by_name_prefix("Patrol triage: ")
        known_tabs = {s.tab_id: s for s in self._subagents.values() if s.tab_id}
        # Retirements while the backend was down produced no notification.
        for record in list(self._subagents.values()):
            if record.closed:
                continue
            parent = record.parent_tab_id and self.runtime.get_tab(record.parent_tab_id)
            own = record.tab_id and self.runtime.get_tab(record.tab_id)
            if record.parent_tab_id and (not parent or parent.archived):
                await self._close(record, "parent tab archived or deleted")
            elif not own or own.archived:
                await self._close(record, "subagent tab archived or deleted")
            elif own.subagent_id != record.id:
                # Restored by the user as an ordinary Chat; _close keeps the tab.
                await self._close(record, "subagent tab detached")
            elif not record.keep:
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
            if await retire_collected_turn_notification(
                self,
                record,
                turn,
                direct_result_poll=direct_result_poll,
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
        self, req: SubagentCreate, *, created_by: Optional[str] = None
    ) -> Tuple[Subagent, SubagentTurn]:
        self._require_running_service()
        digest = _create_digest(req)
        if req.call_id is None:
            return await self._create_locked(req, digest, created_by)
        async with self._keyed(f"create:{req.call_id}"):
            for record in self._subagents.values():
                if record.call_id == req.call_id:
                    if record.request_digest != digest:
                        raise SubagentError(
                            409,
                            f"call_id {req.call_id} was already used with a different request",
                        )
                    return record, record.turns[0]
            return await self._create_locked(req, digest, created_by)

    async def _create_locked(
        self, req: SubagentCreate, digest: str, created_by: Optional[str]
    ) -> Tuple[Subagent, SubagentTurn]:
        from .cross_reviewer import extract_resolved_fast

        agent_type, model, effort, base_env = await self._resolve_subagent_defaults(req)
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
            cwd=cwd,
            env_preset=req.env_preset,
            name=name,
            keep=req.keep,
            notify_parent=req.notify_parent or "auto",
            solo_mode=solo_mode,
            created_at=utc_now(),
            created_by=created_by,
            call_id=req.call_id,
            request_digest=digest,
        )
        try:
            tab = await self.runtime.create_tab(
                name=name,
                cwd=cwd,
                solo_mode=solo_mode,
                agent_type=agent_type,
                session_kind=SessionKind.CHAT,
                env=env,
                parent_tab_id=parent_id,
                subagent_id=subagent_id,
                workspace_id=attribution[0] if attribution else None,
                workspace_name=attribution[1] if attribution else None,
            )
        except SubagentError:
            raise
        except ValueError as exc:
            raise SubagentError(400, str(exc)) from exc
        record.tab_id = tab.id
        try:
            # The parent may have been retired while the tab was starting.
            current = parent_id and self.runtime.get_tab(parent_id)
            if parent_id and (not current or current.archived):
                raise SubagentError(409, f"Parent tab {parent_id} was closed")
            turn = self._new_turn(req.call_id, req.timeout_seconds, digest)
            turn.notify_parent = req.notify_parent or record.notify_parent
            record.turns.append(turn)
            # Durable first, then visible: a record that was never saved must
            # not look running in memory (nor be returned to a call_id retry).
            try:
                await self._save(pending=record)
            except (OSError, ValueError, TypeError) as exc:
                logger.exception("Failed to persist new subagent %s", record.id)
                raise SubagentError(
                    503,
                    f"Could not record subagent state ({exc}); its Chat tab was archived and "
                    "nothing ran. Retry with the same call_id.",
                ) from exc
        except BaseException:
            await self._archive_tab(tab.id)
            raise
        if self._shutting_down:
            # stop() already joined its tasks; spawning now would outlive it.
            await self._archive_tab(tab.id)
            try:
                await self._save()  # drop the never-published record from disk
            except Exception:
                logger.exception("Failed to drop unpublished subagent %s", record.id)
            raise SubagentError(
                503,
                "Claude Hub is shutting down; the subagent's Chat tab was archived and "
                "nothing ran. Retry with the same call_id after it restarts.",
            )
        self._subagents[record.id] = record
        pref_block = ""
        if _DOT_PREF_HEADER not in req.prompt:
            from .dot.context import recall_worker_preferences

            ws_id = attribution[0] if attribution else ""
            ws_name = attribution[1] if attribution else Path(cwd).name
            pref_block = recall_worker_preferences(
                ws_id,
                ws_name,
                req.prompt,
                writable=True,
            )
        self._spawn(
            record,
            turn,
            wrap_first_prompt(req.prompt, preferences=pref_block),
            req.prompt,
        )
        # A parent retired during the save found no published record to close.
        current = parent_id and self.runtime.get_tab(parent_id)
        if parent_id and (not current or current.archived):
            self._track(
                self._close(record, "parent tab archived or deleted"),
                f"subagent-close-{record.id}",
            )
        return record, turn

    async def send(
        self, subagent_id: str, req: SubagentTurnCreate
    ) -> Tuple[Subagent, SubagentTurn]:
        self._require_running_service()
        async with self._keyed(f"turns:{subagent_id}"):
            record = self.get(subagent_id)
            digest = _turn_digest(req)
            if req.call_id is not None:
                for turn in record.turns:
                    if turn.call_id == req.call_id:
                        if turn.request_digest != digest:
                            raise SubagentError(
                                409,
                                f"call_id {req.call_id} was already used with a different request",
                            )
                        return record, turn
            if record.closed or record.id in self._closing:
                raise SubagentError(409, f"Subagent {subagent_id} is closed")
            if any(t.status == SubagentTurnStatus.RUNNING for t in record.turns):
                raise SubagentError(409, f"Subagent {subagent_id} is still running a turn")
            retained = record.retain_until
            if retained is not None and retained <= utc_now():
                raise SubagentError(
                    409,
                    f"Subagent {subagent_id} timed out and its resume window closed at "
                    f"{retained.isoformat(timespec='seconds')}",
                )
            if not record.keep and retained is None:
                raise SubagentError(
                    409, "Only subagents created with keep=true accept follow-up turns"
                )
            lease_turn_id: Optional[str] = None
            if retained is not None:
                # Hot resume: the lease is replaced by this live turn.
                task = self._retain_tasks.pop(record.id, None)
                if task is not None:
                    task.cancel()
                record.retain_until = None
                lease_turn_id = record.turns[-1].turn_id if record.turns else None
            turn = self._new_turn(req.call_id, req.timeout_seconds, digest)
            turn.notify_parent = req.notify_parent or record.notify_parent
            record.turns.append(turn)
            try:
                await self._save()
            except BaseException as exc:
                record.turns.remove(turn)
                if retained is not None:
                    # A failed save must not consume the timeout lease: the
                    # caller retries with the same call_id, and the record has
                    # to stay resumable (or be reaped) exactly as before.
                    record.retain_until = retained
                    if lease_turn_id is not None:
                        schedule_retention_reaper(self, record, lease_turn_id)
                if isinstance(exc, (OSError, ValueError, TypeError)):
                    logger.exception("Failed to persist subagent turn on %s", subagent_id)
                    raise SubagentError(
                        503,
                        f"Could not record subagent state ({exc}); nothing was sent. "
                        "Retry with the same call_id.",
                    ) from exc
                raise
            self._spawn(record, turn, req.prompt, req.prompt)
            return record, turn

    async def cancel(
        self, subagent_id: str, turn_id: Optional[str] = None
    ) -> Tuple[Subagent, Optional[SubagentTurn]]:
        """Cancel the running turn, or only ``turn_id`` when given (no-op once it ended)."""
        record = self.get(subagent_id)
        if turn_id is not None:
            turn = self._turn(record, turn_id)
            if turn.status == SubagentTurnStatus.RUNNING:
                self._acknowledge_turn_escalation(record, turn, "cancel")
                await self._retire_parent_advisory(record, turn, reason="cancelled_by_parent")
            await self._cancel_running(record, turn_id=turn_id)
            return record, turn
        for active_turn in record.turns:
            if active_turn.status == SubagentTurnStatus.RUNNING:
                self._acknowledge_turn_escalation(record, active_turn, "cancel")
                await self._retire_parent_advisory(
                    record, active_turn, reason="cancelled_by_parent"
                )
        await self._cancel_running(record)
        return record, (record.turns[-1] if record.turns else None)

    def _running_turn(self, record: Subagent) -> Optional[SubagentTurn]:
        for turn in reversed(record.turns):
            if turn.status == SubagentTurnStatus.RUNNING:
                return turn
        return None

    def _acknowledge_turn_escalation(
        self,
        record: Subagent,
        turn: SubagentTurn,
        action: str,
        *,
        unlock_renewal: bool = True,
    ) -> None:
        controller = self._controllers.get(turn.turn_id)
        if controller is not None and action in {"steer", "extend", "cancel"}:
            controller.acknowledge_parent_action(
                action,  # type: ignore[arg-type]
                unlock_renewal=unlock_renewal,
            )
        turn.advisory_acknowledged = True
        turn.advisory_acknowledged_by = action
        if action in {"steer", "extend"} and unlock_renewal:
            turn.pause_auto_renew = False
            turn.efficiency_state = "healthy"
            if record.tab_id:
                self._reset_tab_efficiency(record.tab_id)

    def _reset_tab_efficiency(self, tab_id: str) -> None:
        if self.runtime.reset_efficiency is not None:
            try:
                self.runtime.reset_efficiency(tab_id)
            except Exception:
                logger.debug("Failed to reset efficiency tracker for tab %s", tab_id, exc_info=True)

    async def steer(
        self,
        subagent_id: str,
        message: str,
        *,
        restart_with_salvage: bool = False,
    ) -> SubagentSteerResponse:
        """Steer a running subagent in place without rejecting with 409 Still running.

        Uses ``nudge_active_turn`` when supported; otherwise safely queues at the
        next boundary or (with ``restart_with_salvage=True``) performs a warm
        salvage restart carrying the parent's corrective instruction.
        """
        self._require_running_service()
        cleaned = message.strip()
        if not cleaned:
            raise SubagentError(400, "Steer message must not be blank")
        async with self._keyed(f"turns:{subagent_id}"):
            record = self.get(subagent_id)
            if record.closed or record.id in self._closing:
                raise SubagentError(409, f"Subagent {subagent_id} is closed")
            turn = self._running_turn(record)
            if turn is None:
                raise SubagentError(
                    409,
                    f"Subagent {subagent_id} is not currently running a turn; "
                    "use `agent send` for a follow-up turn",
                )
            assert record.tab_id is not None

            steer_prompt = (
                f"[Parent steering instruction]\n{cleaned}\n\n"
                "Apply this direction immediately while preserving useful work already completed."
            )
            accepted = False
            if self.runtime.nudge_tab is not None:
                try:
                    accepted = bool(
                        await self.runtime.nudge_tab(record.tab_id, steer_prompt, turn.turn_id)
                    )
                except Exception:
                    logger.warning(
                        "In-flight steer failed for subagent %s", subagent_id, exc_info=True
                    )
                    accepted = False

            if accepted:
                self._acknowledge_turn_escalation(record, turn, "steer", unlock_renewal=True)
                await self._retire_parent_advisory(record, turn, reason="steered_by_parent")
                try:
                    await self._save()
                except Exception:
                    logger.debug("Failed to persist steer acknowledgement", exc_info=True)
                return SubagentSteerResponse(
                    subagent_id=record.id,
                    turn_id=turn.turn_id,
                    delivery="in_flight",
                    acknowledged=True,
                    efficiency_reset=True,
                    detail="Delivered in-flight steering instruction to the running turn.",
                )

            # Re-verify liveness after awaiting nudge_tab so a turn that finished
            # concurrently never strands an orphaned queued_boundary steer.
            if (
                record.closed
                or record.id in self._closing
                or turn.status != SubagentTurnStatus.RUNNING
            ):
                raise SubagentError(
                    409,
                    f"Subagent {subagent_id} turn ended before steer could be delivered; "
                    "use `agent send` for a follow-up turn",
                )

            if restart_with_salvage:
                self._acknowledge_turn_escalation(record, turn, "steer", unlock_renewal=True)
                await self._retire_parent_advisory(record, turn, reason="steered_restart")
                self._restarting_for_steer.add(record.id)
                try:
                    await self._cancel_running(record, turn_id=turn.turn_id)
                    salvage = await collect_turn_salvage(self.runtime.collect_salvage, record, turn)
                    salvage_block = render_salvage(salvage) if salvage is not None else ""
                    followup_prompt = (
                        f"{salvage_block}\n\n{steer_prompt}" if salvage_block else steer_prompt
                    )
                    budget = turn.initial_timeout_seconds or turn.timeout_seconds
                    new_turn = self._new_turn(
                        f"agent-steer-restart-{uuid.uuid4().hex[:12]}",
                        budget,
                        _digest({"steer_restart": cleaned, "from_turn": turn.turn_id}),
                    )
                    new_turn.notify_parent = turn.notify_parent
                    record.turns.append(new_turn)
                    await self._save()
                    self._spawn(record, new_turn, followup_prompt, cleaned)
                finally:
                    self._restarting_for_steer.discard(record.id)
                return SubagentSteerResponse(
                    subagent_id=record.id,
                    turn_id=new_turn.turn_id,
                    delivery="restarted_with_salvage",
                    acknowledged=True,
                    efficiency_reset=True,
                    detail=(
                        "Provider does not support in-flight steering; cancelled cleanly, "
                        "collected salvage, and started a warm follow-up turn."
                    ),
                )

            # Provider cannot accept in-flight steer: queue for next boundary while
            # keeping the still-stuck running turn's renewal & loop counters intact.
            self._acknowledge_turn_escalation(record, turn, "steer", unlock_renewal=False)
            await self._retire_parent_advisory(record, turn, reason="steered_queued_boundary")
            self._pending_boundary_steers.setdefault(record.id, []).append(steer_prompt)
            try:
                await self._save()
            except Exception:
                logger.debug("Failed to persist queued boundary steer", exc_info=True)
            return SubagentSteerResponse(
                subagent_id=record.id,
                turn_id=turn.turn_id,
                delivery="queued_boundary",
                acknowledged=True,
                efficiency_reset=False,
                detail=(
                    "Provider does not support native in-flight steering; queued the instruction "
                    "for the next safe boundary (or re-run with --restart-with-salvage)."
                ),
            )

    async def extend(
        self,
        subagent_id: str,
        minutes: float,
        *,
        reason: Optional[str] = None,
    ) -> SubagentExtendResponse:
        """Explicitly extend a running subagent's budget and unlock auto-renewal."""
        self._require_running_service()
        if minutes < 1.0 or minutes > 60.0:
            raise SubagentError(400, "minutes must be between 1 and 60")
        async with self._keyed(f"turns:{subagent_id}"):
            record = self.get(subagent_id)
            if record.closed or record.id in self._closing:
                raise SubagentError(409, f"Subagent {subagent_id} is closed")
            turn = self._running_turn(record)
            if turn is None:
                raise SubagentError(
                    409,
                    f"Subagent {subagent_id} has no running turn to extend",
                )
            controller = self._controllers.get(turn.turn_id)
            if controller is not None:
                effective = controller.extend_budget(minutes)
            else:
                turn.timeout_seconds = float(turn.timeout_seconds) + float(minutes) * 60.0
                effective = turn.timeout_seconds
            turn.timeout_seconds = effective
            turn.pause_auto_renew = False
            turn.advisory_acknowledged = True
            turn.advisory_acknowledged_by = "extend"
            turn.efficiency_state = "healthy"
            if record.tab_id:
                self._reset_tab_efficiency(record.tab_id)
            await self._retire_parent_advisory(record, turn, reason="extended_by_parent")
            try:
                await self._save()
            except Exception:
                logger.debug("Failed to persist subagent budget extension", exc_info=True)
            return SubagentExtendResponse(
                subagent_id=record.id,
                turn_id=turn.turn_id,
                added_minutes=float(minutes),
                effective_timeout_seconds=effective,
                pause_auto_renew=False,
                acknowledged=True,
                reason=reason,
            )

    async def close(self, subagent_id: str, reason: str = "closed by caller") -> Subagent:
        record = self.get(subagent_id)
        if not await self._close(record, reason) and not record.closed:
            raise SubagentError(
                503,
                "Archiving the subagent's Chat tab failed; it stays open, retry close",
            )
        return record

    async def purge_by_name_prefix(self, prefix: str = "Patrol triage: ") -> List[str]:
        """Remove legacy subagent records (and their owned tabs) matching ``prefix``."""
        if not prefix:
            return []
        if not self._started and not self._subagents:
            await asyncio.to_thread(self._load)
        matched = [
            record for record in list(self._subagents.values()) if record.name.startswith(prefix)
        ]
        purged_ids: List[str] = []
        retained_ids: set[str] = set()
        for record in matched:
            await self._cancel_running(record)
            tab_retired = True
            if record.tab_id:
                tab = self.runtime.get_tab(record.tab_id)
                if tab is not None and tab.subagent_id == record.id:
                    tab_retired = False
                    if self.runtime.delete_tab is not None:
                        try:
                            tab_retired = bool(await self.runtime.delete_tab(record.tab_id))
                        except Exception:
                            logger.exception("Failed to delete subagent tab %s", record.tab_id)
                    else:
                        tab_retired = await self._archive_tab(record.tab_id)
                    if not tab_retired and self.runtime.get_tab(record.tab_id) is None:
                        tab_retired = True
            if not tab_retired:
                # Retain the record in durable state so the next startup or
                # purge retries deleting its tab instead of orphaning it.
                retained_ids.add(record.id)
                continue
            self._subagents.pop(record.id, None)
            purged_ids.append(record.id)
        for tab in list(self.runtime.list_tabs()):
            if (
                tab.subagent_id
                and tab.name.startswith(prefix)
                and not tab.workspace_id
                and tab.subagent_id not in retained_ids
                and tab.subagent_id not in self._subagents
            ):
                if self.runtime.delete_tab is not None:
                    try:
                        await self.runtime.delete_tab(tab.id)
                        continue
                    except Exception:
                        logger.exception("Failed to delete orphan subagent tab %s", tab.id)
                await self._archive_tab(tab.id)
        if purged_ids:
            try:
                await self._save()
            except Exception:
                logger.exception("Failed to persist subagent state after purging %s*", prefix)
        return purged_ids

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

    @staticmethod
    def _budget_recorder(turn: SubagentTurn) -> Callable[[float, int, bool], None]:
        """Mirror renewals onto the live turn so readers see the real budget."""

        def publish(effective: float, renewals: int, wind_down: bool) -> None:
            turn.timeout_seconds = effective
            turn.renewal_count = renewals
            turn.wind_down_issued = wind_down

        return publish

    def _build_turn_controller(
        self, record: Subagent, turn: SubagentTurn
    ) -> TurnDeadlineController:
        async def _on_advisory(kind: Any, reason: str, progress: TurnProgressSnapshot) -> None:
            await self._deliver_parent_advisory(record, turn, str(kind), reason, progress)

        async def _on_withdraw(reason: str) -> None:
            await self._retire_parent_advisory(record, turn, reason=reason)

        return build_deadline_controller(
            turn,
            on_change=self._budget_recorder(turn),
            has_parent=bool(record.parent_tab_id),
            on_parent_advisory=_on_advisory,
            on_withdraw_advisory=_on_withdraw,
            on_escalation_state_change=self._escalation_recorder(turn),
        )

    def _spawn(self, record: Subagent, turn: SubagentTurn, text: str, visible: str) -> None:
        self._done[turn.turn_id] = asyncio.Event()
        controller = self._build_turn_controller(record, turn)
        self._controllers[turn.turn_id] = controller
        self._tasks[turn.turn_id] = self._track(
            self._execute(record, turn, text, visible, controller=controller),
            f"subagent-{record.id}-{turn.turn_id}",
        )

    @staticmethod
    def _escalation_recorder(
        turn: SubagentTurn,
    ) -> Callable[[str, bool, Optional[datetime], bool, Optional[str]], None]:
        def publish(
            eff_state: str,
            pause_auto_renew: bool,
            escalated_at: Optional[datetime],
            acknowledged: bool,
            acknowledged_by: Optional[str],
        ) -> None:
            turn.efficiency_state = eff_state
            turn.pause_auto_renew = pause_auto_renew
            turn.advisory_escalated_at = escalated_at
            turn.advisory_acknowledged = acknowledged
            turn.advisory_acknowledged_by = acknowledged_by

        return publish

    @staticmethod
    def _format_parent_advisory_message(
        record: Subagent,
        turn: SubagentTurn,
        advisory_kind: str,
        reason: str,
        progress: TurnProgressSnapshot,
    ) -> str:
        elapsed_s = max(0, int((utc_now() - turn.started_at).total_seconds()))
        elapsed_m, rem_s = divmod(elapsed_s, 60)
        tokens_part = (
            f" | last_call_input_tokens={progress.last_call_input_tokens:,}"
            if progress.last_call_input_tokens
            else ""
        )
        steps_lines = (
            "\n".join(f"  - {step}" for step in progress.recent_steps_brief[-3:])
            if progress.recent_steps_brief
            else "  - (no recent tool steps recorded)"
        )
        header = (
            f"[Sub-agent efficiency advisory] `{record.id}` ({record.name}) is STILL RUNNING"
            if advisory_kind == "inefficiency_alert"
            else f"[Sub-agent milestone update] `{record.id}` ({record.name}) is STILL RUNNING"
        )
        action_note = (
            "If you do not intervene within 5 minutes, automatic budget renewal will pause and "
            "the subagent will wind down gracefully with salvage (no forced kill)."
            if advisory_kind == "inefficiency_alert"
            else "This heavy task is progressing healthily and continues renewing automatically."
        )
        return (
            f"{header}\n"
            f"- State: `{progress.efficiency_state}` | Reason: {reason}\n"
            f"- Elapsed: {elapsed_m}m{rem_s:02d}s | Renewals: {turn.renewal_count} | "
            f"Tools: {progress.tool_calls_total} (unique_ratio={progress.unique_call_ratio:.2f}, "
            f"err_streak={progress.err_streak}){tokens_part}\n"
            f"- Recent steps:\n{steps_lines}\n"
            f"- Guidance: {action_note}\n"
            f"- Available actions:\n"
            f'  - Steer in place: `claude-hub agent steer {record.id} --message "<guidance>"`\n'
            f'  - Grant more budget: `claude-hub agent extend {record.id} --minutes 20 --reason "<why>"`\n'
            f"  - Stop & salvage: `claude-hub agent cancel {record.id}`"
        )

    async def _deliver_parent_advisory(
        self,
        record: Subagent,
        turn: SubagentTurn,
        advisory_kind: str,
        reason: str,
        progress: TurnProgressSnapshot,
    ) -> Optional[str]:
        if not record.parent_tab_id or self._shutting_down:
            return None
        enqueue = self.runtime.enqueue_parent_advisory
        if enqueue is None:
            return None
        msg = self._format_parent_advisory_message(record, turn, advisory_kind, reason, progress)
        call_id = (
            f"subagent-advisory:{record.id}:{turn.turn_id}:{advisory_kind}:{uuid.uuid4().hex[:8]}"
        )
        label = (
            f"Advisory: {record.name} ({progress.efficiency_state})"
            if advisory_kind == "inefficiency_alert"
            else f"Milestone: {record.name} (renewed {turn.renewal_count}x)"
        )
        try:
            message_id = await enqueue(
                record.parent_tab_id,
                subagent_id=record.id,
                subagent_name=record.name,
                turn_id=turn.turn_id,
                source_tab_id=record.tab_id,
                call_id=call_id,
                message=msg,
                label=label,
                advisory_kind=advisory_kind,
                reason=reason,
            )
            turn.advisory_message_id = message_id
            return message_id
        except Exception:
            logger.warning(
                "Failed to deliver subagent_advisory for %s to parent %s",
                record.id,
                record.parent_tab_id,
                exc_info=True,
            )
            return None

    async def _retire_parent_advisory(
        self,
        record: Subagent,
        turn: SubagentTurn,
        *,
        reason: str = "recovered",
    ) -> int:
        if not record.parent_tab_id:
            return 0
        retire = self.runtime.retire_parent_advisory
        if retire is None:
            return 0
        try:
            return int(
                await retire(
                    record.parent_tab_id,
                    subagent_id=record.id,
                    turn_id=turn.turn_id,
                    message_id=None,
                    reason=reason,
                )
            )
        except Exception:
            logger.debug("Failed to retire subagent_advisory for %s", record.id, exc_info=True)
            return 0

    async def _execute(
        self,
        record: Subagent,
        turn: SubagentTurn,
        text: str,
        visible: str,
        *,
        controller: Optional[TurnDeadlineController] = None,
    ) -> None:
        status = SubagentTurnStatus.FAILED
        final_text: Optional[str] = None
        truncated = False
        error: Optional[str] = None

        if controller is None:
            controller = self._build_turn_controller(record, turn)
            self._controllers[turn.turn_id] = controller
        try:
            assert record.tab_id is not None
            answer = await self.runtime.run_turn(
                record.tab_id,
                text,
                turn.turn_id,
                visible,
                turn.timeout_seconds,
                deadline_controller=controller,
            )
            status = SubagentTurnStatus.COMPLETED
            final_text, truncated = _bounded_text(answer)
        except asyncio.CancelledError:
            # Cancellation is this record's own decision (cancel/close/shutdown);
            # the adapter has already retired the provider turn.
            if self._shutting_down:
                error = "Claude Hub shut down before this subagent turn finished"
            else:
                status, error = SubagentTurnStatus.CANCELLED, "Cancelled"
        except TimeoutError:
            status = SubagentTurnStatus.TIMEOUT
            turn.status = SubagentTurnStatus.TIMEOUT
            turn.timeout_seconds = controller.effective_timeout_seconds
            turn.renewal_count = controller.renewal_count
            turn.wind_down_issued = controller.wind_down_issued
            if not record.keep and self.timeout_retention_seconds > 0 and not self._shutting_down:
                record.retain_until = utc_now() + timedelta(seconds=self.timeout_retention_seconds)
            turn.salvage = await collect_turn_salvage(self.runtime.collect_salvage, record, turn)
            error = format_timeout_error(record, turn)
        except SubagentInteractionRequired:
            error = _interaction_error(record)
        except Exception as exc:
            error = _error_text(exc)
        finally:
            self._controllers.pop(turn.turn_id, None)
        if status != SubagentTurnStatus.TIMEOUT:
            turn.timeout_seconds = controller.effective_timeout_seconds
            turn.renewal_count = controller.renewal_count
            turn.wind_down_issued = controller.wind_down_issued
        turn.status = status
        turn.final_text = final_text
        turn.final_text_truncated = truncated
        turn.error = error
        turn.completed_at = utc_now()
        if record.parent_tab_id and turn.advisory_message_id:
            await self._retire_parent_advisory(record, turn, reason=f"turn_{status.value}")
        if (
            status == SubagentTurnStatus.COMPLETED
            and record.id not in self._restarting_for_steer
            and not self._shutting_down
            and self._pending_boundary_steers.get(record.id)
        ):
            async with self._keyed(f"turns:{record.id}"):
                queued_steers = self._pending_boundary_steers.pop(record.id, [])
                if (
                    queued_steers
                    and not record.closed
                    and record.id not in self._closing
                    and record.id not in self._restarting_for_steer
                    and not self._shutting_down
                    and not any(t.status == SubagentTurnStatus.RUNNING for t in record.turns)
                ):
                    # Deliver queued boundary steer as a follow-up turn before notifying parent.
                    combined = "\n\n".join(queued_steers)
                    self._tasks.pop(turn.turn_id, None)
                    next_turn = self._new_turn(
                        f"agent-steer-boundary-{uuid.uuid4().hex[:12]}",
                        turn.initial_timeout_seconds or turn.timeout_seconds,
                        _digest({"boundary_steer": combined, "after_turn": turn.turn_id}),
                    )
                    next_turn.notify_parent = turn.notify_parent
                    record.turns.append(next_turn)
                    try:
                        await self._save()
                    except Exception:
                        logger.exception(
                            "Failed to persist boundary steer turn %s", next_turn.turn_id
                        )
                    finally:
                        event = self._done.pop(turn.turn_id, None)
                        if event is not None:
                            event.set()
                    self._spawn(record, next_turn, combined, combined)
                    return
        else:
            self._pending_boundary_steers.pop(record.id, None)
        should_notify = (
            status
            in {SubagentTurnStatus.COMPLETED, SubagentTurnStatus.FAILED, SubagentTurnStatus.TIMEOUT}
            and bool(record.parent_tab_id)
            and record.id not in self._restarting_for_steer
            and not self._shutting_down
        )
        if should_notify:
            turn.parent_notify_status = "skipped" if turn.notify_parent == "never" else "pending"
        self._tasks.pop(turn.turn_id, None)
        try:
            await self._save()
        except Exception:
            logger.exception("Failed to persist subagent turn %s", turn.turn_id)
        finally:
            event = self._done.pop(turn.turn_id, None)
            if event is not None:
                event.set()
        if should_notify:
            try:
                if turn.notify_parent == "always":
                    async with self._keyed(f"notify:{turn.turn_id}"):
                        if turn.parent_notify_status == "pending":
                            await self._deliver_parent_notification(record, turn)
                elif turn.notify_parent == "auto":
                    self._track(
                        self._auto_notify_parent_after_grace(record, turn),
                        f"subagent-notify-{turn.turn_id}",
                    )
            except Exception:
                logger.exception("Failed to notify parent for subagent turn %s", turn.turn_id)
        if (
            not record.keep
            and not record.closed
            and record.id not in self._closing
            and record.id not in self._restarting_for_steer
            and not self._shutting_down
        ):
            if status == SubagentTurnStatus.TIMEOUT and record.retain_until is not None:
                # Keep the Chat hot for one follow-up turn instead of archiving
                # work the caller may want to finish seconds later.
                schedule_retention_reaper(self, record, turn.turn_id)
            else:
                self._track(
                    self._close_after_grace(record, f"turn {status.value}"),
                    f"subagent-close-{record.id}",
                )

    async def _auto_notify_parent_after_grace(self, record: Subagent, turn: SubagentTurn) -> None:
        await auto_notify_parent_after_grace(self, record, turn, error_text_fn=_error_text)

    async def _deliver_parent_notification(
        self,
        record: Subagent,
        turn: SubagentTurn,
        *,
        call_id: Optional[str] = None,
        raise_on_error: bool = False,
    ) -> None:
        await deliver_parent_notification(
            self,
            record,
            turn,
            call_id=call_id,
            raise_on_error=raise_on_error,
            error_text_fn=_error_text,
            error_cls=SubagentError,
        )

    async def notify_parent(
        self, subagent_id: str, turn_id: Optional[str] = None
    ) -> Tuple[Subagent, SubagentTurn]:
        self._require_running_service()
        record = self.get(subagent_id)
        turn = self._turn(record, turn_id)
        if turn.status == SubagentTurnStatus.RUNNING:
            raise SubagentError(409, "Subagent turn is still running")
        if not record.parent_tab_id:
            raise SubagentError(409, "Subagent has no parent Chat")
        async with self._keyed(f"notify:{turn.turn_id}"):
            call_id = f"subagent-result:{record.id}:{turn.turn_id}"
            if turn.parent_notify_status in {"failed", "skipped", "delivered"}:
                call_id = (
                    f"subagent-result-manual:{record.id}:{turn.turn_id}:{uuid.uuid4().hex[:8]}"
                )
            # Already queued: leave its receipt and terminal observer intact.
            if turn.parent_notify_status != "queued":
                await self._deliver_parent_notification(
                    record, turn, call_id=call_id, raise_on_error=True
                )
        return record, turn

    def observe_parent_notification_terminal(
        self, message_id: str, state: str, error: Optional[str] = None
    ) -> None:
        if not apply_parent_notification_terminal(
            self._subagents.values(), message_id, state, error
        ):
            return
        if not self._shutting_down:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            self._track(self._save(), f"subagent-notify-terminal-{message_id}")

    async def _close_after_grace(self, record: Subagent, reason: str) -> None:
        if self.archive_grace_seconds > 0:
            await asyncio.sleep(self.archive_grace_seconds)
        await self._close(record, reason)

    async def _cancel_running(self, record: Subagent, *, turn_id: Optional[str] = None) -> None:
        tasks = [
            self._tasks[t.turn_id]
            for t in record.turns
            if t.status == SubagentTurnStatus.RUNNING
            and t.turn_id in self._tasks
            and (turn_id is None or t.turn_id == turn_id)
        ]
        current = asyncio.current_task()
        tasks = [task for task in tasks if task is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=_CANCEL_JOIN_SECONDS)

    async def _close(self, record: Subagent, reason: str) -> bool:
        """Close ``record``; False (and still open, so retryable) if its tab would not archive."""
        if record.closed:
            return True
        if record.id in self._closing:
            return False
        # Claim first: a cancelled turn task must not start its own close. The
        # record reports closed only after its tab is archived, so no reader
        # sees a closed subagent whose Chat is still live. An interrupted close
        # (shutdown) leaves the record open for the next start to reconcile.
        self._closing.add(record.id)
        try:
            task = self._retain_tasks.pop(record.id, None)
            if task is not None:
                task.cancel()
            record.retain_until = None
            await self._cancel_running(record)
            if record.tab_id:
                tab = self.runtime.get_tab(record.tab_id)
                # A tab the user unarchived was detached from this record: keep it.
                if tab is not None and tab.subagent_id == record.id:
                    if not await self._archive_tab(record.tab_id):
                        # Not closed: its tab is live, and the retirement that
                        # closes descendants has not happened. Retry later.
                        return False
            # Close children directly rather than relying on the tab retirement
            # callback alone: an archive that failed after flagging the tab
            # archived never emitted it, and a retry finds the tab archived.
            if record.tab_id:
                for child in [
                    item
                    for item in self._subagents.values()
                    if item.parent_tab_id == record.tab_id and not item.closed
                ]:
                    if not await self._close_child(child):
                        # The parent stays open, so a retry reaches the child.
                        return False
            record.closed = True
            record.closed_at = utc_now()
            record.close_reason = reason
        finally:
            self._closing.discard(record.id)
        try:
            await self._save()
        except Exception:
            logger.exception("Failed to persist closing subagent %s", record.id)
        return True

    async def _close_child(self, child: Subagent) -> bool:
        """Close a child subagent, waiting out a close already in progress."""
        if await self._close(child, "parent subagent closed"):
            return True
        deadline = asyncio.get_running_loop().time() + _CHILD_CLOSE_WAIT_SECONDS
        while child.id in self._closing and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        return child.closed

    async def _archive_tab(self, tab_id: str) -> bool:
        """Archive a subagent tab; True when it is archived or already gone."""
        tab = self.runtime.get_tab(tab_id)
        if tab is None or tab.archived:
            return True
        try:
            await self.runtime.archive_tab(tab_id)
        except Exception:
            logger.exception("Failed to archive subagent tab %s", tab_id)
            return False
        return True

    def _on_tab_retired(self, tab_id: str) -> None:
        affected = [
            s
            for s in self._subagents.values()
            if not s.closed
            and s.id not in self._closing
            and (s.parent_tab_id == tab_id or s.tab_id == tab_id)
        ]
        if not affected or self._shutting_down:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        for record in affected:
            reason = (
                "parent tab archived or deleted"
                if record.parent_tab_id == tab_id
                else "subagent tab archived or deleted"
            )
            self._track(self._close(record, reason), f"subagent-close-{record.id}")


def is_terminal(status: SubagentTurnStatus) -> bool:
    return status in TERMINAL_SUBAGENT_TURN_STATUSES


def subagent_state_path() -> Path:
    from .runtime_isolation import resolve_runtime_home

    return resolve_runtime_home() / "subagents.json"


def _resolve_subagent_workspace(
    parent: Optional[TerminalTab], cwd: str
) -> Optional[WorkspaceAttribution]:
    """Production ResolveWorkspace: parent workspace first, cwd lookup fallback.

    A parent's workspace wins when it still exists and the child cwd is inside
    it (same git repo, including linked worktrees); a REMOTE workspace always
    inherits. Otherwise the child cwd is matched against registered LOCAL
    workspaces, read-only. Any miss leaves the tab unattributed.
    """
    from ..models import ExecutionTarget
    from .workspace_identity import (
        InvalidLocalAgentCwdError,
        validate_local_agent_cwd_for_workspace,
    )
    from .workspace_manager import workspace_manager

    if parent is not None and parent.workspace_id:
        workspace = workspace_manager.get_workspace(parent.workspace_id)
        if workspace is not None:
            if workspace.target == ExecutionTarget.REMOTE:
                return workspace.id, workspace.name
            try:
                validate_local_agent_cwd_for_workspace(
                    workspace.path,
                    cwd,
                    member_paths=tuple(getattr(workspace, "member_paths", ()) or ()),
                )
            except InvalidLocalAgentCwdError:
                pass  # child runs in another repo; try cwd-based lookup below
            else:
                return workspace.id, workspace.name
    workspace = workspace_manager.find_workspace_for_local_path(cwd)
    return (workspace.id, workspace.name) if workspace is not None else None


def _default_runtime() -> SubagentRuntime:
    from . import ttyd_manager
    from .env_preset_resolver import merge_env_with_preset

    async def run_turn(
        tab_id: str,
        text: str,
        turn_id: str,
        visible_text: str,
        timeout_seconds: float,
        *,
        deadline_controller: Optional[TurnDeadlineController] = None,
    ) -> str:
        # Imported lazily: the API facade owns the bound tailer manager.
        from ..api.agent_stream import (
            ExternalInteractionRequired,
            dispatch_tab_chat_and_wait,
        )

        try:
            return await dispatch_tab_chat_and_wait(
                tab_id,
                text,
                turn_id,
                visible_text=visible_text,
                timeout_seconds=timeout_seconds,
                prefer_final_text=True,
                deadline_controller=deadline_controller,
            )
        except ExternalInteractionRequired as exc:
            raise SubagentInteractionRequired(str(exc)) from exc

    async def collect_salvage(
        record: Subagent, turn: SubagentTurn, stream_turn_ids: "tuple[str, ...]"
    ) -> SubagentSalvageDigest:
        from ..api import agent_stream
        from .subagent_salvage import collect_salvage as read_salvage

        store = None
        session = (
            agent_stream._terminal_tab_stream_session(record.tab_id) if record.tab_id else None
        )
        manager = agent_stream._tab_tailer_manager
        if session is not None and manager is not None:
            store = manager.get_store(session.workspace_id, session.id)
        return await read_salvage(
            store=store,
            turn_ids=list(stream_turn_ids),
            cwd=record.cwd,
        )

    def list_tabs() -> Iterable[TerminalTab]:
        return [process.to_schema() for process in list(ttyd_manager.processes.values())]

    async def nudge_tab(tab_id: str, message: str, turn_id: str) -> bool:
        from ..api import agent_stream

        session = agent_stream._terminal_tab_stream_session(tab_id)
        manager = agent_stream._tab_tailer_manager
        if session is None or manager is None:
            return False
        return bool(await manager.nudge_active_turn(session, message, turn_id))

    def reset_efficiency(tab_id: str) -> None:
        from ..api import agent_stream

        manager = agent_stream._tab_tailer_manager
        if manager is None:
            return
        tailer = manager.get_tailer(f"terminal-tab-{tab_id}")
        transport = getattr(tailer, "native_transport", None) if tailer is not None else None
        reset_fn = getattr(transport, "mark_efficiency_resumed", None)
        if callable(reset_fn):
            reset_fn()

    async def enqueue_parent_advisory(tab_id: str, **kwargs: Any) -> str:
        from ..api.routes.agent_stream import messages as chat_messages

        receipt = await chat_messages.enqueue_subagent_advisory(tab_id, **kwargs)
        return receipt.message_id

    async def retire_parent_advisory(tab_id: str, **kwargs: Any) -> int:
        from ..api.routes.agent_stream import messages as chat_messages

        return await chat_messages.retire_subagent_advisory(tab_id, **kwargs)

    return SubagentRuntime(
        create_tab=ttyd_manager.create_tab,
        run_turn=run_turn,
        archive_tab=ttyd_manager.archive_tab,
        get_tab=ttyd_manager.get_tab,
        list_tabs=list_tabs,
        resolve_env=lambda preset, env: merge_env_with_preset(preset=preset, explicit_env=env),
        resolve_workspace=_resolve_subagent_workspace,
        detach_tab=ttyd_manager.detach_subagent_tab,
        delete_tab=ttyd_manager.delete_tab,
        is_tab_busy=default_is_tab_busy,
        notify_parent_tab=default_notify_parent_tab,
        collect_salvage=collect_salvage,
        nudge_tab=nudge_tab,
        reset_efficiency=reset_efficiency,
        enqueue_parent_advisory=enqueue_parent_advisory,
        retire_parent_advisory=retire_parent_advisory,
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
