"""Auto-provisioning of Chat tabs for Feishu Bots in ``per_channel`` mode."""

from __future__ import annotations

import asyncio
import hmac
import inspect
import logging
import math
import time
from typing import Any, Callable

from claude_hub.models import AgentType, SessionKind
from claude_hub.services.bot_pool.common import MAX_CHANNELS_PER_BOT, BotEntry

logger = logging.getLogger(__name__)

AUTO_CHAT_MIN_INTERVAL_SECONDS = 5.0
AUTO_CHAT_CREATE_TIMEOUT_SECONDS = 15.0
DEFAULT_CHAT_AGENT_TYPE = AgentType.CLAUDE
DEFAULT_CHAT_CWD: str | None = None
_MAX_TAB_NAME_CHARS = 64


class FeishuAutoChatError(RuntimeError):
    """Raised when a ``per_channel`` Bot cannot open a new session."""

    def __init__(self, reason: str, user_message: str) -> None:
        super().__init__(user_message)
        self.reason = reason
        self.user_message = user_message


class FeishuChannelLimitError(FeishuAutoChatError):
    """Raised when a Bot already holds ``MAX_CHANNELS_PER_BOT`` channels."""

    def __init__(
        self,
        user_message: str = (
            "This bot could not open a new session because its channel limit has been reached."
        ),
    ) -> None:
        super().__init__("channel_limit_reached", user_message)


class FeishuSenderChannelLimitError(FeishuAutoChatError):
    """Raised when the sender already has an active DM channel on this Bot."""

    def __init__(
        self,
        user_message: str = (
            "This bot could not open a new session because you already have an active session."
        ),
    ) -> None:
        super().__init__("sender_channel_exists", user_message)


class FeishuAutoChatCooldownError(FeishuAutoChatError):
    """Raised when auto-creations on one Bot arrive faster than the cooldown."""

    def __init__(
        self,
        user_message: str = (
            "This bot could not open a new session right now; please wait a few seconds and try again."
        ),
    ) -> None:
        super().__init__("auto_create_rate_limited", user_message)


class FeishuAutoChatCreateError(FeishuAutoChatError):
    """Raised when the underlying Chat tab could not be created."""

    def __init__(
        self,
        user_message: str = (
            "This bot could not open a new session right now; please try again later."
        ),
    ) -> None:
        super().__init__("tab_create_failed", user_message)


def format_dm_tab_name(sender_open_id: str) -> str:
    """Format a new Chat tab name for a Feishu DM using the sender open_id tail."""

    clean = sender_open_id.strip()
    if not clean:
        return "Feishu · DM"
    if len(clean) <= 6:
        return f"Feishu · DM {clean}"[:_MAX_TAB_NAME_CHARS]
    prefix = "ou" if clean.startswith("ou") else clean[:2]
    return f"Feishu · DM {prefix}…{clean[-4:]}"[:_MAX_TAB_NAME_CHARS]


def _short_sender_label(sender_open_id: str) -> str:
    clean = sender_open_id.strip()
    if not clean:
        return ""
    if len(clean) <= 6:
        return clean
    prefix = "ou" if clean.startswith("ou") else clean[:2]
    return f"{prefix}…{clean[-4:]}"


def format_group_tab_name(chat_name: str | None, chat_id: str | None = None) -> str:
    """Format a new Chat tab name for a Feishu group."""

    label = (chat_name or "").strip() or (chat_id or "").strip() or "Group"
    return f"Feishu · {label}"[:_MAX_TAB_NAME_CHARS]


def format_group_member_tab_name(
    chat_name: str | None, chat_id: str | None, sender_open_id: str
) -> str:
    """Format a new Chat tab name for a member's isolated channel in a Feishu group."""

    group_label = (chat_name or "").strip() or (chat_id or "").strip() or "Group"
    sender_label = _short_sender_label(sender_open_id)
    if not sender_label:
        return f"Feishu · {group_label}"[:_MAX_TAB_NAME_CHARS]
    suffix = f" · {sender_label}"
    budget = max(1, _MAX_TAB_NAME_CHARS - len("Feishu · ") - len(suffix))
    return f"Feishu · {group_label[:budget]}{suffix}"[:_MAX_TAB_NAME_CHARS]


def format_bot_workspace_name(bot_name: str | None, bot_id: str | None = None) -> str:
    """Format a default Agent Workspace name for a Feishu Bot."""

    label = (bot_name or "").strip() or (bot_id or "").strip() or "Bot"
    return f"Feishu · {label}"[:_MAX_TAB_NAME_CHARS]


def floor_message_created_at_seconds(message_created_at_ms: int) -> float:
    """Return the largest finite float64 ``sec >= 0.0`` with exact ``sec * 1000 <= ms``."""
    if message_created_at_ms <= 0:
        return 0.0
    sec = message_created_at_ms / 1000.0
    num, den = sec.as_integer_ratio()
    while sec > 0.0 and message_created_at_ms * den < num * 1000:
        sec = math.nextafter(sec, 0.0)
        num, den = sec.as_integer_ratio()
    return sec


class FeishuAutoChatCreator:
    """Create new Chat tabs and enforce ``per_channel`` provisioning limits."""

    def __init__(
        self,
        manager: Any = None,
        *,
        workspace_manager: Any = None,
        tab_creator: Callable[..., Any] | None = None,
        default_agent_type: AgentType = DEFAULT_CHAT_AGENT_TYPE,
        default_cwd: str | None = DEFAULT_CHAT_CWD,
        min_interval_seconds: float = AUTO_CHAT_MIN_INTERVAL_SECONDS,
        create_timeout_seconds: float = AUTO_CHAT_CREATE_TIMEOUT_SECONDS,
        max_channels_per_bot: int = MAX_CHANNELS_PER_BOT,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._manager = manager
        self._workspace_manager = workspace_manager
        self._tab_creator = tab_creator
        self.default_agent_type = default_agent_type
        self.default_cwd = default_cwd
        self.min_interval_seconds = min_interval_seconds
        self.create_timeout_seconds = create_timeout_seconds
        self.max_channels_per_bot = max_channels_per_bot
        self._now = now
        self._last_auto_create_at: dict[tuple[int, str], float] = {}

    def _resolve_manager(self, manager: Any = None) -> Any:
        if manager is not None:
            return manager
        if self._manager is not None:
            return self._manager
        from claude_hub.services import ttyd_manager

        return ttyd_manager

    @staticmethod
    def dm_tab_name(sender_open_id: str) -> str:
        return format_dm_tab_name(sender_open_id)

    @staticmethod
    def group_tab_name(chat_name: str | None, chat_id: str | None = None) -> str:
        return format_group_tab_name(chat_name, chat_id)

    @staticmethod
    def group_member_tab_name(
        chat_name: str | None, chat_id: str | None, sender_open_id: str
    ) -> str:
        return format_group_member_tab_name(chat_name, chat_id, sender_open_id)

    def check_dm_limits(
        self,
        entry: BotEntry,
        sender_open_id: str,
        *,
        now: float | None = None,
        pool_key: int = 0,
    ) -> None:
        if len(entry.bindings) >= self.max_channels_per_bot:
            raise FeishuChannelLimitError()
        if any(
            not binding.is_group and hmac.compare_digest(binding.sender_open_id, sender_open_id)
            for binding in entry.bindings
        ):
            raise FeishuSenderChannelLimitError()
        current_now = self._now() if now is None else now
        last = self._last_auto_create_at.get((pool_key, entry.bot_id))
        if (
            last is not None
            and entry.bindings
            and 0.0 <= current_now - last < self.min_interval_seconds
        ):
            raise FeishuAutoChatCooldownError()

    def check_group_member_limits(
        self,
        entry: BotEntry,
        chat_id: str,
        sender_open_id: str,
        *,
        now: float | None = None,
        pool_key: int = 0,
    ) -> None:
        if len(entry.bindings) >= self.max_channels_per_bot:
            raise FeishuChannelLimitError()
        if any(
            binding.is_group
            and hmac.compare_digest(binding.chat_id, chat_id)
            and binding.member_open_id is not None
            and hmac.compare_digest(binding.member_open_id, sender_open_id)
            for binding in entry.bindings
        ):
            raise FeishuSenderChannelLimitError()
        current_now = self._now() if now is None else now
        last = self._last_auto_create_at.get((pool_key, entry.bot_id))
        if (
            last is not None
            and entry.bindings
            and 0.0 <= current_now - last < self.min_interval_seconds
        ):
            raise FeishuAutoChatCooldownError()

    def record_auto_create(
        self,
        bot_id: str,
        *,
        now: float | None = None,
        pool_key: int = 0,
    ) -> None:
        self._last_auto_create_at[(pool_key, bot_id)] = self._now() if now is None else now

    def reset(self) -> None:
        self._last_auto_create_at.clear()

    def _resolve_workspace_manager(self, workspace_manager: Any = None) -> Any:
        if workspace_manager is not None:
            return workspace_manager
        if self._workspace_manager is not None:
            return self._workspace_manager
        if self._manager is not None or self._tab_creator is not None:
            return None
        try:
            from claude_hub.services.workspace_manager import workspace_manager as default_ws_mgr

            return default_ws_mgr
        except Exception:
            return None

    def resolve_workspace(
        self,
        entry: BotEntry | None,
        *,
        preferred_workspace_id: str | None = None,
        workspace_manager: Any = None,
        create_if_missing: bool = True,
    ) -> tuple[str | None, str | None, str | None]:
        """Resolve (or create on demand) the Workspace for a Feishu Bot channel.

        Returns ``(workspace_id, workspace_name, workspace_path)``.
        """
        ws_mgr = self._resolve_workspace_manager(workspace_manager)
        configured = (entry.workspace_id or "").strip() if entry is not None else ""
        fallback_pref = (preferred_workspace_id or "").strip()
        requested = configured or fallback_pref
        if ws_mgr is None:
            return (requested or None), None, self.default_cwd
        if configured:
            get_fn = getattr(ws_mgr, "get_workspace", None)
            ws = (
                get_fn(configured)
                if callable(get_fn)
                else getattr(ws_mgr, "workspaces", {}).get(configured)
            )
            if ws is None:
                raise FeishuAutoChatError(
                    "workspace_missing",
                    "This bot could not open a new session because its configured Workspace was not found.",
                )
            return (
                str(getattr(ws, "id", configured)),
                getattr(ws, "name", None),
                getattr(ws, "path", None) or self.default_cwd,
            )
        if fallback_pref:
            get_fn = getattr(ws_mgr, "get_workspace", None)
            ws = (
                get_fn(fallback_pref)
                if callable(get_fn)
                else getattr(ws_mgr, "workspaces", {}).get(fallback_pref)
            )
            if ws is not None:
                return (
                    str(getattr(ws, "id", fallback_pref)),
                    getattr(ws, "name", None),
                    getattr(ws, "path", None) or self.default_cwd,
                )
        if not create_if_missing or entry is None:
            return None, None, self.default_cwd
        ws_name = format_bot_workspace_name(entry.name, entry.bot_id)
        list_fn = getattr(ws_mgr, "list_workspaces", None)
        existing_list = (
            list_fn() if callable(list_fn) else list(getattr(ws_mgr, "workspaces", {}).values())
        )
        for candidate in existing_list:
            if getattr(candidate, "name", None) == ws_name:
                return (
                    str(getattr(candidate, "id", "")),
                    getattr(candidate, "name", None),
                    getattr(candidate, "path", None) or self.default_cwd,
                )
        create_fn = getattr(ws_mgr, "create_workspace", None)
        if not callable(create_fn):
            return None, None, self.default_cwd
        try:
            import os
            from pathlib import Path

            from claude_hub.models import WorkspaceCreate

            cwd = self.default_cwd or os.getcwd()
            if not cwd or not os.path.isdir(cwd):
                cwd = str(Path.home())
            created = create_fn(WorkspaceCreate(name=ws_name, path=cwd, allow_duplicate=True))
            return (
                str(getattr(created, "id", "")) or None,
                getattr(created, "name", None),
                getattr(created, "path", None) or cwd,
            )
        except Exception as exc:
            logger.warning("Feishu auto-chat workspace creation failed: %s", type(exc).__name__)
            return None, None, self.default_cwd

    async def create_tab(
        self,
        name: str,
        *,
        manager: Any = None,
        timeout_seconds: float | None = None,
        cwd: str | None = None,
        entry: BotEntry | None = None,
        preferred_workspace_id: str | None = None,
        workspace_manager: Any = None,
    ) -> str:
        effective_timeout = (
            self.create_timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        effective_cwd = cwd if cwd is not None else self.default_cwd
        if cwd is None and (entry is not None or preferred_workspace_id is not None):
            _ws_id, _ws_name, resolved_cwd = self.resolve_workspace(
                entry,
                preferred_workspace_id=preferred_workspace_id,
                workspace_manager=workspace_manager,
            )
            if resolved_cwd is not None:
                effective_cwd = resolved_cwd
        try:
            if self._tab_creator is not None:
                result = self._tab_creator(name)
                if inspect.isawaitable(result):
                    result = await asyncio.wait_for(result, timeout=effective_timeout)
            else:
                target_manager = self._resolve_manager(manager)
                result = target_manager.create_tab(
                    name=name,
                    session_kind=SessionKind.CHAT,
                    agent_type=self.default_agent_type,
                    cwd=effective_cwd,
                )
                if inspect.isawaitable(result):
                    result = await asyncio.wait_for(result, timeout=effective_timeout)
        except FeishuAutoChatError:
            raise
        except Exception as exc:
            logger.warning("Feishu auto-chat tab creation failed: %s", type(exc).__name__)
            raise FeishuAutoChatCreateError() from exc

        if isinstance(result, str) and result.strip():
            return result.strip()
        tab_id = getattr(result, "id", None)
        if isinstance(tab_id, str) and tab_id.strip():
            return tab_id.strip()
        raise FeishuAutoChatCreateError()

    async def create_chat_tab(self, name: str, *, manager: Any = None) -> str:
        return await self.create_tab(name, manager=manager)

    async def delete_tab(self, tab_id: str, *, manager: Any = None) -> None:
        target_manager = self._resolve_manager(manager)
        delete_fn = getattr(target_manager, "delete_tab", None)
        if delete_fn is None:
            return
        try:
            outcome = delete_fn(tab_id)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception:
            logger.warning("Failed to roll back auto-created Feishu Chat tab %s", tab_id)


FeishuAutoChatProvisioner = FeishuAutoChatCreator
