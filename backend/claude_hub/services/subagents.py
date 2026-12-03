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
from datetime import timedelta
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

from ..models import AgentType, SessionKind, StreamModelOption, TerminalTab
from ..models.schema_domains.runtime import REASONING_EFFORTS
from ..models.subagent import (
    SUBAGENT_ID_ENV,
    SUBAGENT_MAX_DEPTH,
    SUBAGENT_MAX_WAIT_SECONDS,
    TERMINAL_SUBAGENT_TURN_STATUSES,
    Subagent,
    SubagentCreate,
    SubagentTurn,
    SubagentTurnCreate,
    SubagentTurnStatus,
    utc_now,
)
from .agent_stream.providers.spec import all_specs
from .local_storage import read_document, write_document
from .subagent_parent_notify import (
    default_is_tab_busy,
    default_notify_parent_tab,
    format_parent_wakeup_message,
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


RunTurn = Callable[[str, str, str, str, float], Awaitable[str]]
"""``run_turn(tab_id, text, turn_id, visible_text, timeout_seconds) -> final text``.

Must cancel the provider turn itself before raising ``TimeoutError``, retire
it when the awaiting task is cancelled, and raise
``SubagentInteractionRequired`` after retiring a turn that awaits input.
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
            | ({"fast"} if req.fast is None else set()),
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
        notify_grace_seconds: float = 2.0,
    ) -> None:
        self.path = path
        self.runtime = runtime
        self.archive_grace_seconds = archive_grace_seconds
        self.notify_grace_seconds = notify_grace_seconds
        self._subagents: Dict[str, Subagent] = {}
        self._tasks: Dict[str, asyncio.Task[None]] = {}  # running turn_id -> task
        self._done: Dict[str, asyncio.Event] = {}  # turn_id -> completion event
        self._locks: Dict[str, List[Any]] = {}  # key -> [lock, holders+waiters]
        # Every task this service spawns (turns, closes), so stop() can join them.
        self._background: set[asyncio.Task[Any]] = set()
        # Records whose close is in progress (claimed before the tab is archived).
        self._closing: set[str] = set()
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
            state = {
                "version": _STATE_VERSION,
                "subagents": {key: value.model_dump(mode="json") for key, value in records.items()},
            }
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
                reason = "Claude Hub restarted" if record.id in interrupted else "turn finished"
                await self._close(record, reason)
        # A crash between tab creation and record update can leave a tab that
        # no record owns; archive it (history stays restorable). A subagent tab
        # the user unarchived was detached (no subagent_id), so it is kept.
        for tab in list(self.runtime.list_tabs()):
            if tab.subagent_id and not tab.archived:
                owner = known_tabs.get(tab.id) or self._subagents.get(tab.subagent_id)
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
        wait = min(max(wait_seconds, 0.0), SUBAGENT_MAX_WAIT_SECONDS)
        if turn.status == SubagentTurnStatus.RUNNING and wait > 0:
            event = self._done.get(turn.turn_id)
            if event is not None:
                try:
                    await asyncio.wait_for(event.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
        if (
            collect
            and turn.status in TERMINAL_SUBAGENT_TURN_STATUSES
            and turn.caller_collected_at is None
        ):
            turn.caller_collected_at = utc_now()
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
        from .cross_review_settings import read_subagent_settings
        from .cross_reviewer import (
            CrossReviewCandidate,
            discover_priority_maso,
            is_candidate_below_reserve,
            is_candidate_quota_exhausted,
            read_cached_quota_map,
            resolve_candidate_variant,
            resolve_priority_target,
        )

        agent_type = req.agent_type
        if agent_type == AgentType.TERMINAL:
            raise SubagentError(400, "agent_type must be a Chat provider, not terminal")
        try:
            env = self.runtime.resolve_env(req.env_preset, dict(req.env))
        except ValueError as exc:
            raise SubagentError(400, str(exc)) from exc

        model = req.model.strip() if req.model else None
        effort = req.effort.strip().lower() if req.effort else None
        quota_map = await read_cached_quota_map()
        default_model: str | None = None
        default_effort: str | None = None
        if agent_type is None:
            target = await resolve_priority_target(
                maso_env=env,
                quota_by_provider=quota_map,
                allowed_agent_types={
                    AgentType.CLAUDE,
                    AgentType.CODEX,
                    AgentType.CURSOR,
                    AgentType.MASO,
                    AgentType.ANTIGRAVITY,
                    AgentType.TRAEX,
                },
            )
            if target is None:
                raise SubagentError(503, "No eligible subagent provider is available")
            agent_type, default_model, default_effort, target_env = target
            # Discovery supplies transport details, never overrides caller env.
            # Apply model/effort defaults below after checking explicit values.
            spec = all_specs()[agent_type]
            model_keys = {spec.model_env_key, *spec.effort_env_keys}
            env = {**{k: v for k, v in target_env.items() if k not in model_keys}, **env}

        spec = all_specs()[agent_type]
        env_model = (env.get(spec.model_env_key) or "").strip() if spec.model_env_key else ""
        model = model or env_model or None
        effort = effort or next(
            (
                env[key].strip().lower()
                for key in spec.effort_env_keys
                if (env.get(key) or "").strip()
            ),
            None,
        )
        catalog: list[StreamModelOption] = []
        discovered_default: str | None = None
        if req.agent_type is None:
            model = model or default_model
            effort = effort or default_effort
            if agent_type == AgentType.MASO and (not model or effort):
                base_url, catalog, discovered_default = await discover_priority_maso(env=env)
                if base_url:
                    env.setdefault("MASO_BASE_URL", base_url)
                model = model or discovered_default
        else:
            settings = await asyncio.to_thread(read_subagent_settings)
            matching = [
                pref
                for pref in settings.preferred_candidates
                if pref.provider == agent_type.value
                and (model is None or pref.model in {None, model})
            ]
            needs_maso_discovery = agent_type == AgentType.MASO and (
                not model
                or bool(effort)
                or any(pref.model is None or bool(pref.effort) for pref in matching)
            )
            if needs_maso_discovery:
                base_url, catalog, discovered_default = await discover_priority_maso(env=env)
                if base_url:
                    env.setdefault("MASO_BASE_URL", base_url)

            def _pref_candidate(pref: Any) -> CrossReviewCandidate:
                pref_model = pref.model or (
                    discovered_default if agent_type == AgentType.MASO else None
                )
                cand = CrossReviewCandidate(pref.provider, pref_model, pref.effort, env)
                if agent_type == AgentType.MASO and pref.effort and catalog:
                    resolved_pref = resolve_candidate_variant(cand, catalog)
                    if resolved_pref is not None:
                        return resolved_pref
                return cand

            matching.sort(
                key=lambda pref: is_candidate_below_reserve(
                    _pref_candidate(pref),
                    quota_map,
                    settings.quota_reserve_percent,
                )
            )
            chosen = next(
                (
                    pref
                    for pref in matching
                    if not is_candidate_quota_exhausted(
                        _pref_candidate(pref),
                        quota_map,
                    )
                ),
                matching[0] if matching else None,
            )
            if chosen:
                model = model or chosen.model
                effort = effort or chosen.effort
            if agent_type == AgentType.MASO and not model:
                model = discovered_default
        fast = req.fast
        if fast is None and req.agent_type is not None and chosen is not None:
            fast = bool(getattr(chosen, "fast", False))
        candidate = CrossReviewCandidate(agent_type.value, model, effort, env)
        if agent_type in {AgentType.MASO, AgentType.CURSOR} and (
            effort or (fast and agent_type == AgentType.CURSOR)
        ):
            if agent_type == AgentType.CURSOR:
                from .agent_stream.native import available_models_for

                catalog = await available_models_for("cursor")
            if effort:
                resolved = resolve_candidate_variant(candidate, catalog)
                if resolved is None:
                    raise SubagentError(
                        400, "The selected model does not advertise that reasoning effort"
                    )
                model, effort = resolved.model, resolved.effort
                candidate = resolved
            if fast and agent_type == AgentType.CURSOR and model:
                from .cross_reviewer import resolve_cursor_fast_model

                model = resolve_cursor_fast_model(model, catalog)
                candidate = CrossReviewCandidate(agent_type.value, model, effort, env)
        from .agent_stream.providers.model_options import apply_provider_fast_env

        apply_provider_fast_env(agent_type, env, model=model, fast=fast)
        if is_candidate_quota_exhausted(candidate, quota_map):
            raise SubagentError(503, "The requested subagent provider/model is quota-exhausted")
        return agent_type, model, effort, env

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
        agent_type, model, effort, base_env = await self._resolve_subagent_defaults(req)
        env = self._launch_env(
            req, agent_type=agent_type, model=model, effort=effort, base_env=base_env
        )
        parent = self._resolve_parent(req)
        cwd = self._resolve_cwd(req, parent)
        attribution = self._resolve_attribution(parent, cwd)
        # Unless the caller chooses, a subagent follows its parent's approval
        # policy; without a parent nobody could approve, so it runs solo.
        if req.solo_mode is not None:
            solo_mode = req.solo_mode
        elif agent_type == AgentType.ANTIGRAVITY:
            solo_mode = False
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
            model=model,
            effort=effort,
            fast=req.fast,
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
            if not record.keep:
                raise SubagentError(
                    409, "Only subagents created with keep=true accept follow-up turns"
                )
            if any(t.status == SubagentTurnStatus.RUNNING for t in record.turns):
                raise SubagentError(409, f"Subagent {subagent_id} is still running a turn")
            turn = self._new_turn(req.call_id, req.timeout_seconds, digest)
            turn.notify_parent = req.notify_parent or record.notify_parent
            record.turns.append(turn)
            try:
                await self._save()
            except BaseException as exc:
                record.turns.remove(turn)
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
            await self._cancel_running(record, turn_id=turn_id)
            return record, turn
        await self._cancel_running(record)
        return record, (record.turns[-1] if record.turns else None)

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
            request_digest=digest,
        )

    def _track(self, coro: Awaitable[Any], name: str) -> "asyncio.Task[Any]":
        task: asyncio.Task[Any] = asyncio.ensure_future(coro)
        task.set_name(name)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    def _spawn(self, record: Subagent, turn: SubagentTurn, text: str, visible: str) -> None:
        self._done[turn.turn_id] = asyncio.Event()
        self._tasks[turn.turn_id] = self._track(
            self._execute(record, turn, text, visible),
            f"subagent-{record.id}-{turn.turn_id}",
        )

    async def _execute(self, record: Subagent, turn: SubagentTurn, text: str, visible: str) -> None:
        status = SubagentTurnStatus.FAILED
        final_text: Optional[str] = None
        truncated = False
        error: Optional[str] = None
        try:
            assert record.tab_id is not None
            answer = await self.runtime.run_turn(
                record.tab_id, text, turn.turn_id, visible, turn.timeout_seconds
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
            error = (
                f"No final answer within {turn.timeout_seconds:g} seconds; the turn was cancelled"
            )
        except SubagentInteractionRequired:
            error = _interaction_error(record)
        except Exception as exc:
            error = _error_text(exc)
        turn.status = status
        turn.final_text = final_text
        turn.final_text_truncated = truncated
        turn.error = error
        turn.completed_at = utc_now()
        should_notify = (
            status
            in {SubagentTurnStatus.COMPLETED, SubagentTurnStatus.FAILED, SubagentTurnStatus.TIMEOUT}
            and bool(record.parent_tab_id)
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
            and not self._shutting_down
        ):
            self._track(
                self._close_after_grace(record, f"turn {status.value}"),
                f"subagent-close-{record.id}",
            )

    async def _auto_notify_parent_after_grace(self, record: Subagent, turn: SubagentTurn) -> None:
        if self.notify_grace_seconds > 0:
            await asyncio.sleep(self.notify_grace_seconds)
        if self._shutting_down or not record.parent_tab_id:
            return
        async with self._keyed(f"notify:{turn.turn_id}"):
            # A manual delivery during the grace period already satisfied this intent.
            if turn.parent_notify_status != "pending":
                return
            try:
                parent_busy = await self.runtime.is_tab_busy(record.parent_tab_id)
            except Exception as exc:
                turn.parent_notify_status = "failed"
                turn.parent_notify_error = _error_text(exc)
                await self._save()
                return
            if turn.caller_collected_at is not None and parent_busy:
                turn.parent_notify_status = "skipped"
                await self._save()
                return
            await self._deliver_parent_notification(record, turn)

    async def _deliver_parent_notification(
        self,
        record: Subagent,
        turn: SubagentTurn,
        *,
        call_id: Optional[str] = None,
        raise_on_error: bool = False,
    ) -> None:
        failure_exc: Optional[SubagentError] = None
        try:
            if not record.parent_tab_id:
                raise SubagentError(409, "Subagent has no parent Chat")
            if self.runtime.notify_parent_tab is None:
                raise SubagentError(409, "Parent Chat notification is unavailable")
            message_id = await self.runtime.notify_parent_tab(
                record.parent_tab_id,
                subagent_id=record.id,
                subagent_name=record.name,
                turn_id=turn.turn_id,
                source_tab_id=record.tab_id,
                call_id=call_id or f"subagent-result:{record.id}:{turn.turn_id}",
                message=format_parent_wakeup_message(record, turn),
                label=f"Sub-agent result: {record.name}",
            )
        except Exception as exc:
            raw_status = getattr(exc, "status", getattr(exc, "status_code", None))
            http_status = raw_status if isinstance(raw_status, int) else 503
            detail = _error_text(exc)
            turn.parent_notify_status = "skipped" if http_status in {404, 409} else "failed"
            turn.parent_notify_error = detail
            failure_exc = SubagentError(http_status, detail)
        else:
            turn.parent_notify_status = "queued"
            turn.parent_notify_message_id = message_id
            turn.parent_notify_error = None
            turn.parent_notified_at = utc_now()
        await self._save()
        if raise_on_error and failure_exc is not None:
            raise failure_exc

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
        if state not in {"completed", "failed", "cancelled"}:
            return
        for record in list(self._subagents.values()):
            for turn in record.turns:
                if turn.parent_notify_message_id == message_id:
                    turn.parent_notify_status = "delivered" if state == "completed" else "failed"
                    turn.parent_notify_error = (
                        None if state == "completed" else (error or f"Parent notification {state}")
                    )
                    if not self._shutting_down:
                        try:
                            asyncio.get_running_loop()
                        except RuntimeError:
                            return
                        self._track(self._save(), f"subagent-notify-terminal-{turn.turn_id}")
                    return

    async def _close_after_grace(self, record: Subagent, reason: str) -> None:
        if self.archive_grace_seconds > 0:
            await asyncio.sleep(self.archive_grace_seconds)
        if record.tab_id:
            tab = self.runtime.get_tab(record.tab_id)
            if (
                tab is not None
                and tab.subagent_id == record.id
                and getattr(tab, "last_viewed_at", None) is not None
            ):
                # A user who opened the subagent tab in a pane keeps it as an
                # ordinary Chat: detach instead of archiving out from under them.
                self.runtime.detach_tab(record.tab_id)
                reason = "subagent tab detached"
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
                validate_local_agent_cwd_for_workspace(workspace.path, cwd)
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
        tab_id: str, text: str, turn_id: str, visible_text: str, timeout_seconds: float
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
            )
        except ExternalInteractionRequired as exc:
            raise SubagentInteractionRequired(str(exc)) from exc

    def list_tabs() -> Iterable[TerminalTab]:
        return [process.to_schema() for process in list(ttyd_manager.processes.values())]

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
