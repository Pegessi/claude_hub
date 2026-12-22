"""Dot tab ownership, turn preparation, and journal synchronization."""

from datetime import datetime
from typing import Any, Optional

from claude_hub.services.dot.prompts import (
    MORNING_PATROL_CRON,
    MORNING_PATROL_MESSAGE,
    RETIRED_PATROL_MESSAGES,
    RETIRED_TIDY_MESSAGES,
)
from claude_hub.services.dot.runtime.common import (
    _JOURNAL_TEXT_LIMIT,
    _SENT_TURNS_KEPT,
    MAX_SESSION_AGE,
    MAX_SESSION_TURNS,
    NOTIFY_REPEAT_SECONDS,
    QUIET_REPLY,
    RETIRED_WAKE_MESSAGES,
    TAB_STREAM_SESSION_PREFIX,
    TAB_STREAM_WORKSPACE_ID,
    TIDY_CRON,
    TIDY_MESSAGE,
    WAKE_INTERVAL_SECONDS,
    WAKE_MESSAGE,
    WATCH_INTERVAL_SECONDS,
    YIELD_PAUSE_SECONDS,
    DotIndex,
    DotStore,
    TurnPack,
    TurnPlan,
    _parse_time,
    _sent_turns,
    asyncio,
    build_session_pack,
    build_turn_pack,
    json,
    logger,
    now_iso,
    reach_note,
    time,
    utc_now,
    uuid,
)


def _classify_dot_system_turn(
    text: str,
    turn_metadata: Optional[dict[str, Any]] = None,
    *,
    state: Optional[dict[str, Any]] = None,
) -> tuple[bool, bool, bool]:
    """Return ``(is_hub_system_turn, is_tidy_turn, is_patrol_turn)`` from structured metadata or schedules."""
    meta = turn_metadata or {}
    origin = str(meta.get("origin") or "")
    if origin in ("web", "feishu", "hub_message"):
        return False, False, False
    system_kind = str(meta.get("system_turn_kind") or "")
    if system_kind == "tidy" or origin == "tidy":
        return True, True, False
    if system_kind == "patrol" or origin == "patrol":
        return True, False, True
    if system_kind == "event_wake" or bool(meta.get("event_wake")):
        return True, False, False
    sched_id = str(meta.get("scheduled_task_id") or "")
    if sched_id and isinstance(state, dict):
        if sched_id == state.get("tidy_schedule_id"):
            return True, True, False
        if sched_id == state.get("patrol_schedule_id"):
            return True, False, True
        if sched_id == state.get("wake_schedule_id"):
            return True, False, False
    if origin in ("event_wake", "wake") or bool(meta.get("yields_to_user")):
        sched_name = str(meta.get("scheduled_task_name") or "").lower()
        if "tidy" in sched_name:
            return True, True, False
        if "patrol" in sched_name or "morning" in sched_name:
            return True, False, True
        if text == TIDY_MESSAGE or text in RETIRED_TIDY_MESSAGES:
            return True, True, False
        if text == MORNING_PATROL_MESSAGE or text in RETIRED_PATROL_MESSAGES:
            return True, False, True
        return True, False, False
    if origin == "scheduled_task":
        return False, False, False
    if meta:
        return False, False, False
    # Exact schedule prompt match only for direct unit-test calls without turn_metadata
    if text == TIDY_MESSAGE or text in RETIRED_TIDY_MESSAGES:
        return True, True, False
    if text == MORNING_PATROL_MESSAGE or text in RETIRED_PATROL_MESSAGES:
        return True, False, True
    if text == WAKE_MESSAGE or text in RETIRED_WAKE_MESSAGES:
        return True, False, False
    return False, False, False


class DotSessionService(object):
    """One Dot per Hub runtime. Every method is safe to call when Dot is not set up."""

    def __init__(self, store: Optional[DotStore] = None) -> None:
        self.store = store or DotStore()
        self.index = DotIndex(self.store)
        self._journal_lock: Optional[asyncio.Lock] = None
        self._setup_lock: Optional[asyncio.Lock] = None
        self._wake_pending = False
        self._yielded_at = float("-inf")
        self._woke_at = float("-inf")
        self._notified: dict[str, float] = {}
        self._watch_task: Optional[asyncio.Task[None]] = None
        self._state_cache: tuple[tuple[int, int, int], dict[str, Any]] = (
            (-1, -1, -1),
            {},
        )

    def _utc_now(self) -> datetime:
        return utc_now()

    def _watch_interval_seconds(self) -> float:
        return WATCH_INTERVAL_SECONDS

    def _wake_interval_seconds(self) -> int:
        return WAKE_INTERVAL_SECONDS

    def _yield_pause_seconds(self) -> float:
        return YIELD_PAUSE_SECONDS

    def _notify_repeat_seconds(self) -> float:
        return NOTIFY_REPEAT_SECONDS

    def _peek_state(self) -> dict[str, Any]:
        """Read state without creating the home (cheap; called on every Chat turn)."""
        path = self.store.home / "state.json"
        try:
            info = path.stat()
        except OSError:
            return {}
        key = (info.st_ino, info.st_mtime_ns, info.st_size)
        cached_key, cached = self._state_cache
        if cached_key == key:
            return cached
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        state = value if isinstance(value, dict) else {}
        self._state_cache = (key, state)
        return state

    def _in_flight_hub_event_ids(self, state: Optional[dict[str, Any]] = None) -> set[str]:
        """Event IDs currently held in-flight by provider-accepted wake turns."""
        data = state if isinstance(state, dict) else self.store.read_state()
        held: set[str] = set()
        for turn in _sent_turns(data):
            if turn.get("hub") and turn.get("acked"):
                for item_id in turn.get("ids") or []:
                    if item_id:
                        held.add(str(item_id))
        return held

    def visible_inbox(
        self,
        *,
        unread_only: bool = True,
        due_only: bool = False,
        now_epoch: Optional[float] = None,
    ) -> list[dict[str, Any]]:
        """List inbox items, hiding wake events currently held in-flight when unread_only=True."""
        items = self.store.list_inbox(
            unread_only=unread_only,
            due_only=due_only,
            now_epoch=now_epoch,
        )
        if not unread_only:
            return items
        held = self._in_flight_hub_event_ids()
        if not held:
            return items
        return [item for item in items if str(item.get("id") or "") not in held]

    def tab_id(self) -> Optional[str]:
        value = self._peek_state().get("tab_id")
        return value if isinstance(value, str) and value else None

    def session_pack(self) -> str:
        """The current session's stable pack (no turn is counted)."""
        return str(self._peek_state().get("session_pack") or "")

    def is_dot_tab(self, tab_id: Optional[str]) -> bool:
        return bool(tab_id) and tab_id == self.tab_id()

    def is_set_up(self) -> bool:
        return self.tab_id() is not None

    def is_system_schedule(self, schedule_id: Optional[str]) -> bool:
        """Dot's own wake-up, tidy, or morning patrol schedule: its turns give way to the user."""
        state = self._peek_state()
        return bool(schedule_id) and schedule_id in (
            state.get("wake_schedule_id"),
            state.get("tidy_schedule_id"),
            state.get("patrol_schedule_id"),
        )

    def is_tidy_schedule(self, schedule_id: Optional[str]) -> bool:
        """True when ``schedule_id`` is Dot's standing memory-tidy schedule."""
        state = self._peek_state()
        return bool(schedule_id) and schedule_id == state.get("tidy_schedule_id")

    def is_system_turn(self, turn_id: Optional[str]) -> bool:
        """The Chat turn is a run of Dot's wake-up, tidy, or patrol schedule."""
        from ... import workspace_manager

        if not turn_id:
            return False
        return any(
            run.client_turn_id == turn_id and self.is_system_schedule(run.scheduled_task_id)
            for run in list(workspace_manager.scheduled_task_runs.values())
        )

    def drop_queued_system_runs(self) -> None:
        """Queued wake-up, tidy, or patrol runs would take the Chat when a stopped turn ends.

        The user's message goes first; the wake-up is asked for again by ``yield_turn``.
        """
        from ... import workspace_manager

        state = self._peek_state()
        dropped = 0
        for key in ("wake_schedule_id", "tidy_schedule_id", "patrol_schedule_id"):
            if state.get(key):
                dropped += workspace_manager.drop_pending_scheduled_task_runs(
                    state[key], "gave way to the user"
                )
        if dropped:
            self._wake_pending = True
            self._yielded_at = time.monotonic()

    def yield_turn(self) -> None:
        """A wake-up or tidy turn was stopped for the user: it did not happen.

        Its events remain unread in HubEventStream and are released from in-flight
        reservation so the next wake-up delivers them cleanly. Legacy tentatively-read
        rows (if any) are rolled back BEFORE clearing ``ids`` in ``state.json`` so a
        process crash mid-yield can never drop events.
        """
        self._wake_pending = True
        self._yielded_at = time.monotonic()
        with self.store.lock:
            state = self.store.read_state()
            sent = _sent_turns(state)
            turn = sent[-1] if sent else {}
            if not turn.get("hub"):
                return
            ids = (
                [str(one) for one in turn.get("ids") or [] if one]
                if (turn.get("db_tentative_read") or "db_tentative_read" not in turn)
                else []
            )
            if ids:
                self.store.mark_inbox_unread(ids)
            turn["acked"] = False
            turn["db_tentative_read"] = False
            turn["ids"] = []
            prev_snap = turn.get("prev_turn_pack_snapshot")
            setattr(self.store, "_turn_pack_snapshot", prev_snap)
            self.store.update_state(
                sent_turns=sent,
                turn_pack_snapshot=prev_snap,
            )

    def setup_lock(self) -> asyncio.Lock:
        """Serialize setup, identity edits and execution replacement on one owner."""
        if self._setup_lock is None:
            self._setup_lock = asyncio.Lock()
        return self._setup_lock

    async def ensure_tab(self, env: Optional[dict[str, str]] = None) -> str:
        """Create (or reuse) the Dot Chat tab and its standing schedules."""
        async with self.setup_lock():
            from ..execution import recover_execution_locked

            await recover_execution_locked(self)
            return await self._ensure_tab(env)

    async def _ensure_tab(self, env: Optional[dict[str, str]]) -> str:
        from ....models.schemas import AgentType, SessionKind
        from ... import ttyd_manager

        self.store.ensure()
        tab_id = self.tab_id()
        tab = ttyd_manager.get_tab(tab_id) if tab_id else None
        if tab is not None and getattr(tab, "archived", False):
            await ttyd_manager.unarchive_tab(tab.id)
        if tab is None:
            agent_type = AgentType(self._peek_state().get("execution_agent_type", "claude"))
            if tab_id:
                from ..execution import execution_view, replace_execution_locked

                result = await replace_execution_locked(
                    self,
                    expected_revision=execution_view(self)["revision"],
                    agent_type=agent_type,
                    env=dict(env or {}) if agent_type == AgentType.CLAUDE else {},
                    restore_standing_schedules=True,
                )
                return str(result["tab_id"])
            created = await ttyd_manager.create_tab(
                name=self.store.read_identity()["name"],
                cwd=str(self.store.home),
                solo_mode=True,
                agent_type=agent_type,
                session_kind=SessionKind.CHAT,
                env=(env or None) if agent_type == AgentType.CLAUDE else None,
            )
            tab_id = created.id
            self.store.update_state(
                tab_id=tab_id,
                session_conversation_id=None,
                session_turns=0,
                journal_seq=-1,
                session_pack=None,
                turn_pack_snapshot=None,
            )
            setattr(self.store, "_turn_pack_snapshot", None)
            await asyncio.to_thread(self.store.commit, "dot: new chat tab")
        assert tab_id is not None
        self.ensure_schedules(tab_id)
        return tab_id

    def env_seed_needed(self, env: Optional[dict[str, str]]) -> bool:
        """True when the Dot tab still runs on the built-in fallback env."""
        from ....models.schemas import AgentType
        from ... import ttyd_manager
        from ...ttyd_manager import DEFAULT_CLAUDE_LAUNCH_ENV

        tab_id = self.tab_id()
        tab = ttyd_manager.get_tab(tab_id) if tab_id and env else None
        if tab is None or getattr(tab, "agent_type", AgentType.CLAUDE) != AgentType.CLAUDE:
            return False
        current = dict(getattr(tab, "env", None) or {})
        return current in ({}, DEFAULT_CLAUDE_LAUNCH_ENV) and current != dict(env or {})

    def ensure_schedules(
        self,
        tab_id: str,
        *,
        migrate: bool = False,
        include_patrol: bool = True,
    ) -> None:
        """Keep standing schedules and migrate custom Chat schedules with their Dot tab."""
        from ....models.schemas import (
            ScheduledTaskCreate,
            ScheduledTaskKind,
            ScheduledTaskUpdate,
        )
        from ... import workspace_manager

        state = self.store.read_state()
        previous_tab_id = state.get("tab_id")
        system_ids = {
            state.get("wake_schedule_id"),
            state.get("tidy_schedule_id"),
            state.get("patrol_schedule_id"),
        }
        if previous_tab_id and previous_tab_id != tab_id:
            for task in list(workspace_manager.scheduled_tasks.values()):
                if (
                    task.kind == ScheduledTaskKind.CHAT_TURN
                    and task.tab_id == previous_tab_id
                    and task.id not in system_ids
                ):
                    workspace_manager.update_scheduled_task(
                        task.id, ScheduledTaskUpdate(tab_id=tab_id)
                    )
        timings: list[tuple[str, str, dict[str, Any], str, tuple[str, ...]]] = [
            (
                "wake_schedule_id",
                "Dot wake-up",
                {"interval_seconds": self._wake_interval_seconds()},
                WAKE_MESSAGE,
                RETIRED_WAKE_MESSAGES,
            ),
            (
                "tidy_schedule_id",
                "Dot nightly tidy",
                {"cron": TIDY_CRON},
                TIDY_MESSAGE,
                RETIRED_TIDY_MESSAGES,
            ),
        ]
        if include_patrol or state.get("patrol_schedule_id"):
            timings.append(
                (
                    "patrol_schedule_id",
                    "Dot morning obligation check",
                    {"cron": MORNING_PATROL_CRON},
                    MORNING_PATROL_MESSAGE,
                    RETIRED_PATROL_MESSAGES,
                )
            )
        for key, name, timing, message, retired_messages in timings:
            existing = workspace_manager.scheduled_tasks.get(state.get(key) or "")
            if existing is not None:
                if migrate:
                    if existing.tab_id != tab_id:
                        workspace_manager.update_scheduled_task(
                            existing.id, ScheduledTaskUpdate(tab_id=tab_id)
                        )
                    continue
                update: dict[str, Any] = {}
                if existing.tab_id != tab_id:
                    update.update(tab_id=tab_id, enabled=True)
                    update.update(
                        {
                            field: getattr(existing, field, None) or value
                            for field, value in timing.items()
                        }
                    )
                if any(getattr(existing, field, None) is None for field in timing):
                    update.update(timing)
                if existing.message in retired_messages:
                    update["message"] = message
                if update:
                    workspace_manager.update_scheduled_task(
                        existing.id, ScheduledTaskUpdate(**update)
                    )
                continue
            created = workspace_manager.create_scheduled_task(
                ScheduledTaskCreate(
                    name=name,
                    kind=ScheduledTaskKind.CHAT_TURN,
                    tab_id=tab_id,
                    message=message,
                    **timing,
                )
            )
            self.store.update_state(**{key: created.id})

    def ensure_morning_patrol_schedule(self, tab_id: Optional[str] = None) -> Optional[str]:
        """Ensure the standing 10:30 local morning obligation check schedule exists."""
        resolved_tab = tab_id or self.tab_id()
        if not resolved_tab:
            return None
        self.ensure_schedules(resolved_tab, include_patrol=True)
        raw = self.store.read_state().get("patrol_schedule_id")
        return raw if isinstance(raw, str) else None

    def prepare_turn(
        self,
        text: str,
        conversation_id: Optional[str],
        *,
        turn_metadata: Optional[dict[str, Any]] = None,
    ) -> TurnPlan:
        """Decide rotation and build both packs for one Dot turn."""
        self.store.ensure()
        try:
            self.index.sync()
        except Exception:
            logger.warning("dot: index sync failed", exc_info=True)
        feishu_bound = self._feishu_bound()
        with self.store.lock:
            return self._prepare_turn(
                text,
                conversation_id,
                feishu_bound,
                turn_metadata=turn_metadata,
            )

    def _feishu_bound(self) -> bool:
        from ....api.feishu_bot import feishu_bound_to_tab

        tab_id = self.tab_id()
        try:
            return bool(tab_id) and feishu_bound_to_tab(str(tab_id))
        except Exception:
            logger.warning("dot: reading the Feishu binding failed", exc_info=True)
            return False

    def _prepare_turn(
        self,
        text: str,
        conversation_id: Optional[str],
        feishu_bound: bool = False,
        *,
        turn_metadata: Optional[dict[str, Any]] = None,
    ) -> TurnPlan:
        from ...agent_stream.turn_source import is_feishu_provider_text
        from .obligations import local_patrol_stamp

        state = self.store.read_state()
        now = self._utc_now()
        stripped = text.lstrip()
        hub, tidy, patrol = _classify_dot_system_turn(stripped, turn_metadata, state=state)
        patrol_seed = ""
        patrol_stamp = local_patrol_stamp(now)
        patrol_focus_ids: list[str] = []
        patrol_actions: list[dict[str, Any]] = []
        patrol_weekly_action_keys: list[str] = []
        turn_obligations: Optional[dict[str, Any]] = None
        turn_attention: Optional[dict[str, Any]] = None
        if patrol:
            from ... import workspace_manager
            from .obligations import apply_morning_patrol_scan

            scan = apply_morning_patrol_scan(
                self.store,
                workspace_manager,
                stamp=patrol_stamp,
                advance_reminders=False,
                emit_event=True,
                now=now,
            )
            turn_obligations = scan
            if (
                scan.get("active_chats_by_project")
                or scan.get("active_topics")
                or scan.get("friday_parked_review")
            ):
                turn_attention = scan
            if state.get("last_patrol_reminder_stamp") != patrol_stamp:
                patrol_focus_ids = [
                    str(item["id"])
                    for item in (scan.get("focus_waiting_on_user") or [])
                    if isinstance(item.get("id"), str) and item.get("id")
                ]
                patrol_actions = list(scan.get("remindable_actions") or [])
                patrol_weekly_action_keys = [
                    str(item.get("action_key") or "")
                    for item in (scan.get("friday_parked_review") or [])
                    if item.get("action_key")
                ]
            seed_parts: list[str] = []
            for bucket in (
                "awaiting_acceptance",
                "needs_input",
                "failed",
                "focus_waiting_on_user",
            ):
                for entry in scan.get(bucket) or []:
                    title = str(entry.get("title") or "").strip()
                    if title:
                        seed_parts.append(title)
            for group in scan.get("active_chats_by_project") or []:
                for chat in group.get("chats") or []:
                    title = str(chat.get("title") or "").strip()
                    if title:
                        seed_parts.append(title)
            for topic in scan.get("active_topics") or []:
                title = str(topic.get("title") or "").strip()
                if title:
                    seed_parts.append(title)
            if not seed_parts:
                for focus_item in self.store.list_focus():
                    title = str(focus_item.get("title") or "").strip()
                    if title:
                        seed_parts.append(title)
            patrol_seed = " ".join(seed_parts)
        elif not hub:
            low_text = stripped.lower()
            inventory_ask = any(
                token in low_text
                for token in (
                    "早报",
                    "盘点",
                    "主线",
                    "在忙",
                    "进展",
                    "待办",
                    "briefing",
                    "morning patrol",
                    "attention",
                    "inventory",
                )
            )
            if inventory_ask:
                from ... import workspace_manager
                from .obligations import build_unified_attention_snapshot

                snap = build_unified_attention_snapshot(
                    self.store,
                    workspace_manager,
                    now=now,
                    include_topics=True,
                )
                if (
                    snap.get("active_chats_by_project")
                    or snap.get("active_topics")
                    or snap.get("friday_parked_review")
                ):
                    turn_attention = snap
                if snap.get("total"):
                    turn_obligations = snap
        started = _parse_time(state.get("session_started_at"))
        turns = int(state.get("session_turns") or 0)
        same_session = bool(conversation_id) and conversation_id == state.get(
            "session_conversation_id"
        )
        rotate = (
            not conversation_id
            or tidy
            or bool(state.get("rotate_requested"))
            or (same_session and turns >= MAX_SESSION_TURNS)
            or (same_session and started is not None and now - started > MAX_SESSION_AGE)
        )
        new_session = rotate or not same_session
        prepared_generation = str(state.get("session_prepared_generation") or "")
        if new_session or not prepared_generation:
            prepared_generation = str(uuid.uuid4())
        if new_session:
            turns = 0
            system_pack = build_session_pack(self.store)
            prev_snapshot = None
            setattr(self.store, "_turn_pack_snapshot", None)
        else:
            system_pack = str(state.get("session_pack") or "") or build_session_pack(self.store)
            existing_sent = _sent_turns(state)
            last_sent = existing_sent[-1] if existing_sent else {}
            if last_sent and not last_sent.get("acked"):
                prev_snapshot = last_sent.get("prev_turn_pack_snapshot")
                setattr(self.store, "_turn_pack_snapshot", prev_snapshot)
            else:
                prev_snapshot = state.get("turn_pack_snapshot")
                if not isinstance(prev_snapshot, dict):
                    prev_snapshot = getattr(self.store, "_turn_pack_snapshot", None)
        turns += 1
        recall_text = "" if tidy else (patrol_seed or text if patrol else text)
        pack: TurnPack = build_turn_pack(
            self.store,
            self.index,
            recall_text,
            first_turn=new_session,
            session_turn=turns,
            now=now,
            recall=(not hub) or patrol,
            inbox=not tidy,
            wake=hub,
            exclude_event_ids=self._in_flight_hub_event_ids(state),
            previous_snapshot=prev_snapshot,
            obligations=turn_obligations,
            attention=turn_attention,
            reach=reach_note(
                (
                    ("tidy" if tidy else "patrol" if patrol else "wake")
                    if hub
                    else "feishu" if is_feishu_provider_text(stripped) else "web"
                ),
                feishu_bound,
            ),
        )
        delivered = pack.delivered_event_ids
        delivery_id = str(uuid.uuid4())
        meta_target_seq = 0
        if isinstance(turn_metadata, dict):
            try:
                meta_target_seq = int(turn_metadata.get("target_seq") or 0)
            except (TypeError, ValueError):
                meta_target_seq = 0
            if hub and not tidy and not patrol:
                turn_metadata.setdefault("event_wake", True)
                turn_metadata["target_seq"] = max(meta_target_seq, pack.max_delivered_seq)
        sent: dict[str, Any] = {
            "at": self._utc_now().isoformat(),
            "ids": delivered,
            "max_seq": pack.max_delivered_seq,
            "target_seq": pack.max_delivered_seq,
            "delivery_id": delivery_id,
            "first": new_session,
            "db_tentative_read": False,
            "prev_turn_pack_snapshot": prev_snapshot,
            "turn_pack_snapshot": pack.snapshot,
        }
        if hub:
            sent["hub"] = True
            if not tidy and not patrol:
                sent["event_wake"] = True
        if tidy:
            sent["tidy"] = True
        if patrol:
            sent["patrol"] = True
            sent["patrol_stamp"] = patrol_stamp
            if patrol_focus_ids:
                sent["patrol_focus_ids"] = patrol_focus_ids
            if patrol_actions:
                sent["patrol_actions"] = patrol_actions
            if patrol_weekly_action_keys:
                sent["patrol_weekly_action_keys"] = patrol_weekly_action_keys
        updates: dict[str, Any] = {
            "session_conversation_id": None if rotate else conversation_id,
            "session_prepared_generation": prepared_generation,
            "session_turns": turns,
            "session_pack": system_pack,
            "turn_pack_snapshot": prev_snapshot,
            "rotate_requested": True if tidy else None,
            "sent_turns": [*_sent_turns(state), sent][-_SENT_TURNS_KEPT:],
        }
        setattr(self.store, "_turn_pack_snapshot", prev_snapshot)
        if new_session:
            updates["session_started_at"] = now_iso()
        self.store.update_state(**updates)
        return TurnPlan(
            rotate=rotate,
            new_session=new_session,
            prepared_generation=prepared_generation,
            system_pack=system_pack,
            turn_pack=pack.text,
            delivery_id=delivery_id,
            delivered_event_ids=delivered,
        )

    def associate_conversation(
        self,
        conversation_id: str,
        *,
        prepared_generation: str,
        tab_id: str,
    ) -> bool:
        """Associates a prepared Dot session with its provider-owned identity."""
        if not conversation_id or not prepared_generation or not tab_id:
            return False
        self.store.ensure()
        with self.store.lock:
            state = self.store.read_state()
            if state.get("tab_id") != tab_id:
                return False
            if state.get("session_prepared_generation") != prepared_generation:
                return False
            current = state.get("session_conversation_id")
            if current is not None:
                return isinstance(current, str) and current == conversation_id
            self.store.update_state(session_conversation_id=conversation_id)
            return True

    def clear_conversation_association(
        self,
        conversation_id: str,
        *,
        prepared_generation: str,
        tab_id: str,
    ) -> bool:
        """Clears only the still-current failed rotation association."""
        self.store.ensure()
        with self.store.lock:
            state = self.store.read_state()
            if state.get("tab_id") != tab_id:
                return False
            if state.get("session_prepared_generation") != prepared_generation:
                return False
            if state.get("session_conversation_id") != conversation_id:
                return False
            self.store.update_state(session_conversation_id=None, turn_pack_snapshot=None)
            setattr(self.store, "_turn_pack_snapshot", None)
            return True

    def _turn_ended(
        self,
        started_at: Any,
        until: Any,
        ended_at: Any,
        failed: bool,
        cancelled: bool = False,
    ) -> None:
        """Match a finished turn to the turn Dot prepared for it.

        Advances ``hub_event_cursors`` to ``target_seq`` ONLY when a turn
        completes normally without cancellation or failure. If preempted or
        cancelled, unread events remain unread and ``ack_seq`` is rolled back.
        """
        started, bound, ended = (
            _parse_time(started_at),
            _parse_time(until),
            _parse_time(ended_at),
        )
        if ended is None:
            return
        with self.store.lock:
            state = self.store.read_state()
            sent = _sent_turns(state)
            limit = max(bound, ended) if bound is not None else ended
            before = [one for one in sent if (_parse_time(one.get("at")) or ended) <= limit]
            mine = [
                one
                for one in before
                if started is not None
                and bound is not None
                and started <= (_parse_time(one.get("at")) or ended) < bound
            ]
            earlier = [one for one in before if (_parse_time(one.get("at")) or ended) <= ended]
            turn = mine[0] if mine else earlier[-1] if earlier else {}
            if not before:
                return
            rest = [one for one in sent if one not in before]
            changes: dict[str, Any] = {"sent_turns": rest or None}
            if failed or cancelled:
                prev_snap = turn.get("prev_turn_pack_snapshot")
                changes["turn_pack_snapshot"] = prev_snap
                setattr(self.store, "_turn_pack_snapshot", prev_snap)
            elif isinstance(turn.get("turn_pack_snapshot"), dict):
                committed_snap = turn["turn_pack_snapshot"]
                changes["turn_pack_snapshot"] = committed_snap
                setattr(self.store, "_turn_pack_snapshot", committed_snap)
            if failed and turn.get("first"):
                changes["rotate_requested"] = True
            tidied, last = (
                _parse_time(turn.get("at")),
                _parse_time(state.get("last_tidy_at")),
            )
            finished = not failed and not cancelled
            if turn.get("tidy") and finished and tidied and (last is None or tidied > last):
                changes["last_tidy_at"] = turn["at"]
            patrol_stamp = str(turn.get("patrol_stamp") or "")
            if (
                turn.get("patrol")
                and finished
                and patrol_stamp
                and state.get("last_patrol_reminder_stamp") != patrol_stamp
            ):
                from .obligations import advance_patrol_action_reminders

                changes["last_patrol_reminder_stamp"] = patrol_stamp
                patrol_actions = turn.get("patrol_actions")
                weekly_keys = [
                    str(key) for key in (turn.get("patrol_weekly_action_keys") or []) if key
                ]
                if isinstance(patrol_actions, list) and patrol_actions:
                    advance_patrol_action_reminders(
                        self.store,
                        patrol_actions,
                        stamp=patrol_stamp,
                        friday_action_keys=weekly_keys,
                    )
                else:
                    from ...agent_stream.redaction import mask_secrets

                    focus_by_id = {
                        str(item.get("id") or ""): item for item in self.store.list_focus()
                    }
                    for fid in turn.get("patrol_focus_ids") or []:
                        live_focus = focus_by_id.get(str(fid))
                        if live_focus and live_focus.get("waiting_on") == "user":
                            next_count = int(live_focus.get("remind_count") or 0) + 1
                            self.store.update_focus(str(fid), remind_count=next_count)
                            self.store.advance_action_reminder(
                                f"focus:{fid}",
                                kind="focus",
                                ref_id=str(fid),
                                label=mask_secrets(str(live_focus.get("title") or fid)),
                                stamp=patrol_stamp,
                                baseline_count=next_count - 1,
                            )
                    if weekly_keys:
                        self.store.mark_weekly_cleanup_prompted(weekly_keys, stamp=patrol_stamp)
            self.store.update_state(**changes)
            ids = [str(one) for one in turn.get("ids") or [] if one]
            if ids and finished:
                self.store.mark_inbox_read(ids)
            elif ids and turn.get("hub") and turn.get("acked"):
                if turn.get("db_tentative_read") or "db_tentative_read" not in turn:
                    self.store.mark_inbox_unread(ids)
                self._yielded_at = time.monotonic()

    def recover_interrupted_deliveries(self) -> int:
        """Release in-flight wake reservations (and any legacy tentative reads) interrupted by a crash/restart."""
        if not self.store.home.exists():
            return 0
        restored = 0
        with self.store.lock:
            state = self.store.read_state()
            sent = _sent_turns(state)
            if not sent:
                return 0
            earliest_interrupted_prev = sent[0].get("prev_turn_pack_snapshot")
            recovered_snapshot = (
                earliest_interrupted_prev if isinstance(earliest_interrupted_prev, dict) else None
            )
            for turn in sent:
                if turn.get("hub") and turn.get("acked"):
                    ids = [str(one) for one in turn.get("ids") or [] if one]
                    if ids:
                        if turn.get("db_tentative_read") or "db_tentative_read" not in turn:
                            restored += self.store.mark_inbox_unread(ids)
                        else:
                            restored += len(ids)
            setattr(self.store, "_turn_pack_snapshot", recovered_snapshot)
            self.store.update_state(
                sent_turns=None,
                turn_pack_snapshot=recovered_snapshot,
            )
        return restored

    def mark_delivered(self, delivery_id: str | None) -> None:
        """Record turn context delivery after provider input acceptance without advancing read/ACK cursor."""
        if not delivery_id:
            return
        with self.store.lock:
            sent = _sent_turns(self.store.read_state())
            for turn in sent:
                if turn.get("delivery_id") == delivery_id:
                    turn["acked"] = True
                    updates: dict[str, Any] = {"sent_turns": sent}
                    if isinstance(turn.get("turn_pack_snapshot"), dict):
                        updates["turn_pack_snapshot"] = turn["turn_pack_snapshot"]
                        setattr(self.store, "_turn_pack_snapshot", turn["turn_pack_snapshot"])
                    self.store.update_state(**updates)
                    return

    def request_rotation(
        self,
        *,
        prepared_generation: Optional[str] = None,
        tab_id: Optional[str] = None,
    ) -> bool:
        with self.store.lock:
            state = self.store.read_state()
            if tab_id is not None and state.get("tab_id") != tab_id:
                return False
            if (
                prepared_generation is not None
                and state.get("session_prepared_generation") != prepared_generation
            ):
                return False
            self.store.update_state(rotate_requested=True, turn_pack_snapshot=None)
            setattr(self.store, "_turn_pack_snapshot", None)
            return True

    async def notify(self, text: str, *, title: Optional[str] = None, tone: str = "info") -> str:
        """Send ``text`` to the Feishu chat bound to the Dot tab."""
        from ....api.feishu_bot import push_to_tab
        from ...agent_stream.redaction import mask_secrets

        tab_id = self.tab_id()
        if not tab_id:
            return "failed"
        text = mask_secrets(text.strip())
        title = mask_secrets(title.strip()) if title and title.strip() else None
        key = f"{title}\n{text}" if title else text
        now = time.monotonic()
        self._notified = {
            one: at
            for one, at in self._notified.items()
            if now - at < self._notify_repeat_seconds()
        }
        if key in self._notified:
            return "repeat"
        if not await push_to_tab(tab_id, text, title=title, tone=tone):
            return "failed"
        self._notified[key] = now
        return "sent"

    async def on_stream_event(self, event: Any) -> None:
        """Post-persist observer: sync the journal when a Dot turn completes."""
        from ....models.agent_stream import AgentStreamEventType

        if event.type != AgentStreamEventType.TURN_COMPLETED:
            return
        if not self.is_dot_tab(getattr(event, "tab_id", None)):
            return
        try:
            await self.sync_journal()
        except Exception:
            logger.exception("dot journal sync failed")

    async def sync_journal(self) -> int:
        """Append completed Dot exchanges to the journal; returns the number of turns added."""
        from ....models.agent_stream import AgentStreamEventType
        from ...agent_stream.base import is_substantive_answer
        from ...agent_stream.store import AgentStreamStore

        tab_id = self.tab_id()
        if not tab_id:
            return 0
        if self._journal_lock is None:
            self._journal_lock = asyncio.Lock()
        async with self._journal_lock:
            stream = AgentStreamStore(
                TAB_STREAM_WORKSPACE_ID, f"{TAB_STREAM_SESSION_PREFIX}{tab_id}"
            )
            cursor = int(self.store.read_state().get("journal_seq", -1))
            if cursor >= 0 and await stream.count() == 0:
                cursor = -1
            starts: dict[str, tuple[str, Any, dict[str, Any]]] = {}
            ended: list[tuple[Any, Any, bool, bool]] = []
            added = 0
            last_completed = cursor
            while True:
                read_at = self._utc_now()
                page = await stream.read_since(cursor, limit=500)
                for event in page.events:
                    payload = event.payload if isinstance(event.payload, dict) else {}
                    if event.type == AgentStreamEventType.TURN_STARTED and event.turn_id:
                        raw_meta = payload.get("metadata")
                        meta = raw_meta if isinstance(raw_meta, dict) else {}
                        starts[event.turn_id] = (
                            str(payload.get("summary") or ""),
                            event.created_at,
                            meta,
                        )
                        for turn in ended:
                            self._turn_ended(turn[0], event.created_at, *turn[1:])
                        ended.clear()
                    elif event.type == AgentStreamEventType.TURN_COMPLETED:
                        asked, asked_at, meta = starts.pop(event.turn_id or "", ("", None, {}))
                        answer = str(payload.get("assistant_text") or "")
                        last_completed = event.stream_sequence
                        status = payload.get("status")
                        ended.append(
                            (
                                asked_at,
                                event.created_at,
                                status == "failed",
                                status == "cancelled",
                            )
                        )
                        is_sys, _, _ = _classify_dot_system_turn(
                            asked.lstrip(), meta, state=self.store.read_state()
                        )
                        from_hub = (
                            is_sys
                            or self.is_system_turn(event.turn_id)
                            or (event.turn_id or "").startswith("scheduled-")
                        )
                        if from_hub and (answer.strip() == QUIET_REPLY or status == "cancelled"):
                            continue
                        if asked.strip():
                            who = "hub" if from_hub else "you"
                            self.store.append_journal(
                                who, asked[:_JOURNAL_TEXT_LIMIT], _parse_time(asked_at)
                            )
                        if payload.get("status") == "failed":
                            self.store.append_journal(
                                "hub", "(turn failed)", _parse_time(event.created_at)
                            )
                        elif answer and is_substantive_answer(answer):
                            self.store.append_journal(
                                "dot",
                                answer[:_JOURNAL_TEXT_LIMIT],
                                _parse_time(event.created_at),
                            )
                        added += 1
                cursor = page.next_sequence
                if not page.has_more:
                    break
            for turn in ended:
                self._turn_ended(turn[0], read_at, *turn[1:])
            if last_completed != int(self.store.read_state().get("journal_seq", -1)):
                self.store.update_state(journal_seq=last_completed)
            if added:
                await asyncio.to_thread(self.store.commit, f"dot: journal +{added} turn(s)")
            return added
