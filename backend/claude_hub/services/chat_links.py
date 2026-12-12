"""One read model for the Workspace view and provider handoffs, not task ownership."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from pathlib import PurePath
from typing import Literal

from pydantic import BaseModel

from ..models import ExecutionTarget, SessionKind, TerminalTab, Workspace
from ..models.schema_domains.terminal import ChatLinkPreference
from .ttyd_manager import TTYDManager, TTYDProcess


class ChatLink(BaseModel):
    tab_id: str
    mode: Literal["auto", "manual", "off", "managed"]
    workspace_id: str | None = None
    project: str | None = None


class ProjectActivity(BaseModel):
    project: str
    tab_id: str
    title: str
    excerpt: str
    written_at: datetime


def read_project_activity(sources: list[tuple[str, str, str]]) -> list[ProjectActivity]:
    """Read only the existing reply projections, off the event loop."""
    from .agent_stream.redaction import mask_secrets
    from .agent_stream.store import AgentStreamStore, read_stream_summary_sync
    from .terminal_runtime.manager.status import tab_stream_identity

    result = []
    for project, tab_id, title in sources:
        store = AgentStreamStore(*tab_stream_identity(tab_id, None, None))
        summary = read_stream_summary_sync(store.path)
        excerpt = summary.excerpt if summary else None
        if excerpt and excerpt.written_at and excerpt.text.strip():
            result.append(
                ProjectActivity(
                    project=mask_secrets(project),
                    tab_id=tab_id,
                    title=mask_secrets(title)[:96],
                    excerpt=mask_secrets(excerpt.text)[:160],
                    written_at=excerpt.written_at,
                )
            )
    return sorted(result, key=lambda row: row.written_at.timestamp(), reverse=True)[:12]


def _private_tabs() -> set[str]:
    # An external conversation sharing a cwd is not a project participant.
    from ..api.feishu_bot import _entry_bindings, _pool
    from .dot import get_dot_service

    state = get_dot_service()._peek_state()
    pending = state.get("pending_execution")
    ids = {state.get("tab_id")}
    if isinstance(pending, dict):
        ids.update([pending.get("previous_tab_id"), pending.get("candidate_tab_id")])
    ids.update(
        binding.tab_id
        for bot in _pool.snapshot(sync_environment=False).bots
        for binding in _entry_bindings(bot)
    )
    return {value for value in ids if isinstance(value, str)}


def _direct(process: TTYDProcess) -> bool:
    return not (process.managed_session_id or process.workspace_role is not None)


class ChatLinks:
    """Short-lived index; build and consume synchronously on the manager's event loop."""

    def __init__(self, manager: TTYDManager, workspaces: dict[str, Workspace]) -> None:
        self.manager = manager
        self.workspaces = {
            ws.id: ws for ws in workspaces.values() if ws.target == ExecutionTarget.LOCAL
        }
        self.roots: dict[PurePath, list[str]] = defaultdict(list)
        for ws in self.workspaces.values():
            self.roots[PurePath(ws.path)].append(ws.id)
        self.private = _private_tabs()
        self.tabs: dict[str, TTYDProcess] = {}
        self.projects: dict[str, dict[str, str]] = defaultdict(dict)
        for tab in manager.processes.values():
            if (
                tab.session_kind != SessionKind.CHAT
                or tab.target != ExecutionTarget.LOCAL
                or tab.tab_id in self.private
                or tab.parent_tab_id
                or tab.subagent_id
            ):
                continue
            self.tabs[tab.tab_id] = tab
            # Only a person naming a project seeds the vocabulary. A title or
            # message can select an existing project, never create one.
            pref = tab.chat_link
            if _direct(tab) and pref.mode == "manual" and pref.workspace_id and pref.project:
                self.projects[pref.workspace_id].setdefault(pref.project.casefold(), pref.project)

    def _infer(self, workspace_id: str, text: str) -> str | None:
        projects = self.projects.get(workspace_id)
        if not projects:
            return None
        text = text[:4096].casefold()
        matches = {
            name
            for key, name in projects.items()
            if re.search(r"(?<![a-z0-9])" + re.escape(key) + r"(?![a-z0-9])", text)
        }
        for source_id in re.findall(r"[?&]tab=([0-9a-f-]{36})\b", text):
            source = self.tabs.get(source_id)
            if not source or not _direct(source):
                continue
            link = source.chat_link
            if link.workspace_id != workspace_id:
                return None
            if link.project and link.project.casefold() in projects:
                matches.add(projects[link.project.casefold()])
        return next(iter(matches)) if len(matches) == 1 else None

    def resolve(self, tab: TTYDProcess, text: str = "") -> ChatLink:
        if not _direct(tab):
            return ChatLink(tab_id=tab.tab_id, mode="managed", workspace_id=tab.workspace_id)
        pref = tab.chat_link
        link = ChatLink(tab_id=tab.tab_id, mode=pref.mode)
        if pref.mode == "manual":
            if pref.workspace_id in self.workspaces:
                link.workspace_id = pref.workspace_id
                if pref.project and pref.workspace_id:
                    link.project = self.projects[pref.workspace_id][pref.project.casefold()]
            return link
        if pref.mode == "off" or not tab.cwd:
            return link
        # An unrelated checkout under a broad root (e.g. the user's home)
        # must not inherit its conversations. No git probes on every turn.
        roots = self.roots.get(PurePath(tab.cwd), [])
        if len(roots) != 1:
            return link
        workspace_id = roots[0]
        link.workspace_id = workspace_id
        if pref.workspace_id == workspace_id and pref.project:
            link.project = self.projects[workspace_id].get(pref.project.casefold())
        if not link.project:
            link.project = self._infer(workspace_id, f"{tab.name[:256]}\n{text}")
        return link

    def active(self) -> list[ChatLink]:
        return [self.resolve(tab) for tab in self.tabs.values() if not tab.archived]

    def activity_sources(self, workspace_id: str) -> list[tuple[str, str, str]]:
        """Select bounded, explicitly shared sources before reading any streams."""
        if workspace_id not in self.workspaces:
            return []
        sources = [
            tab
            for tab in self.tabs.values()
            if _direct(tab)
            and tab.chat_link.mode == "manual"
            and tab.chat_link.workspace_id == workspace_id
            and tab.chat_link.project
        ]
        sources.sort(key=lambda tab: tab.created_at.timestamp(), reverse=True)
        return [(tab.chat_link.project or "", tab.tab_id, tab.name) for tab in sources[:32]]

    def shared(self, workspace_id: str, project: str) -> list[TTYDProcess]:
        # A title match is enough to find previous work but never consent to
        # publish an old conversation's contents to others.
        return [
            tab
            for tab in self.tabs.values()
            if _direct(tab)
            and tab.chat_link.mode == "manual"
            and tab.chat_link.workspace_id == workspace_id
            and tab.chat_link.project
            and tab.chat_link.project.casefold() == project.casefold()
        ]

    def peers(self, tab_id: str, text: str) -> tuple[str, str, list[TerminalTab]] | None:
        tab = self.manager.processes.get(tab_id)
        # A linked subagent may read its parent's project. Never use the
        # child's prompt to reclassify the parent, nor its cwd as a fallback.
        seen = set()
        while tab and tab.subagent_id and tab.parent_tab_id:
            if (
                tab.tab_id in seen
                or tab.archived
                or tab.tab_id in self.private
                or tab.target != ExecutionTarget.LOCAL
                or tab.session_kind != SessionKind.CHAT
                or not _direct(tab)
            ):
                return None
            seen.add(tab.tab_id)
            tab = self.manager.processes.get(tab.parent_tab_id)
        if not tab or tab.tab_id not in self.tabs or tab.archived or not _direct(tab):
            return None
        link = self.resolve(tab, "" if seen else text)
        if not link.workspace_id or not link.project:
            return None
        if not seen and link.mode == "auto" and text:
            # Store just the unambiguous selection, never the prompt. It is
            # rechecked against the directory and project catalog on every read.
            self.manager.set_chat_link(
                tab_id,
                ChatLinkPreference(
                    mode="auto", workspace_id=link.workspace_id, project=link.project
                ),
            )
        peers = self.shared(link.workspace_id, link.project)
        return (
            self.workspaces[link.workspace_id].name,
            link.project,
            [p.to_schema() for p in peers if p.tab_id != tab.tab_id],
        )


def project_peers(tab_id: str, text: str) -> tuple[str, str, list[TerminalTab]] | None:
    from . import ttyd_manager, workspace_manager

    if tab_id not in ttyd_manager.processes:
        return None
    return ChatLinks(ttyd_manager, workspace_manager.workspaces).peers(tab_id, text)
