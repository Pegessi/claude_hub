"""Manager status responsibilities on the single terminal owner."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Iterable, Optional, Tuple

from ....models import AgentRuntimeStatus, AgentType, SessionKind, TerminalAgentStatus
from ...agent_status_markers import codex_output_is_working
from ..defaults import (
    _ANSI_ESCAPE_RE,
    _ATTENTION_TAIL_PATTERNS,
    _BARE_SHELL_PROMPT_RE,
    _CLAUDE_WORKING_STATUS_RE,
    _CURSOR_WORKING_STATUS_RE,
    _IDLE_TAIL_HINTS,
    _STATUS_CACHE_TTL_SECONDS,
    _WORKING_FRAME_STALE_SECONDS,
    _WORKING_TAIL_PATTERNS,
)
from ..records import _ReplyExcerptCacheEntry
from .host import ManagerHost

if TYPE_CHECKING:
    from ...agent_stream.store import ReplyExcerpt, StreamSummary
    from ...ttyd_manager import TTYDProcess


logger = logging.getLogger("claude_hub.services.ttyd_manager")
_RECENT_ACTIVE_REVIEW_SECONDS = 4 * 3600


def tab_stream_identity(
    tab_id: str,
    workspace_id: Optional[str],
    managed_session_id: Optional[str],
) -> tuple[str, str]:
    """Where this tab's structured stream actually lives.

    A Workspace Chat persists its stream under its managed session
    (``AgentStreamStore(workspace_id, managed_session_id)``, see
    ``services/managed_chat``), while a direct Chat uses the terminal-tab
    namespace. Reading the wrong namespace yields no events at all: no reply
    excerpt, no unread flag, no activity time — which is exactly what the
    Agents scope of the inbox would have shown.
    """
    managed = (managed_session_id or "").strip()
    workspace = (workspace_id or "").strip()
    if managed and workspace:
        return workspace, managed
    return "terminal-tabs", f"terminal-tab-{tab_id}"


def _reply_excerpt_entry(
    path: Path, cached: Optional[_ReplyExcerptCacheEntry]
) -> Optional[_ReplyExcerptCacheEntry]:
    """Stat the stream and rescan it only when it actually grew.

    Runs in a worker thread: both the stat and the bounded tail scan are
    blocking file I/O, and the status poll covers ~40 tabs every 5 seconds.
    """
    # Deferred import: the agent_stream package imports this module's graph.
    from ...agent_stream.store import (
        _REPLY_EXCERPT_MAX_CHARS,
        _REPLY_EXCERPT_SCAN_BYTES,
        read_reply_excerpt,
    )

    try:
        stat_result = path.stat()
    except OSError:
        return None
    if (
        cached is not None
        and cached.mtime_ns == stat_result.st_mtime_ns
        and cached.size == stat_result.st_size
    ):
        return cached
    return _ReplyExcerptCacheEntry(
        mtime_ns=stat_result.st_mtime_ns,
        size=stat_result.st_size,
        excerpt=read_reply_excerpt(path, _REPLY_EXCERPT_MAX_CHARS, _REPLY_EXCERPT_SCAN_BYTES),
    )


class ManagerStatusMixin(ManagerHost):
    def _classify_agent_status(
        self,
        process: TTYDProcess,
        output: str,
        output_hash: str,
        foreground_command: Optional[str],
    ) -> tuple[AgentRuntimeStatus, str, Optional[str], Optional[datetime]]:
        now = self._runtime.datetime.now()
        snapshot = self._status_snapshots.get(process.tab_id)
        last_hash = snapshot.get("hash") if snapshot else None
        last_changed_at = snapshot.get("last_changed_at") if snapshot else None
        frame_first_seen_at = snapshot.get("frame_first_seen_at") if snapshot else None

        if snapshot is None:
            frame_first_seen_at = now
            self._status_snapshots[process.tab_id] = {
                "hash": output_hash,
                "last_changed_at": None,
                "frame_first_seen_at": frame_first_seen_at,
            }
        elif last_hash != output_hash:
            last_changed_at = now
            frame_first_seen_at = now
            self._status_snapshots[process.tab_id] = {
                "hash": output_hash,
                "last_changed_at": last_changed_at,
                "frame_first_seen_at": frame_first_seen_at,
            }
        # else: identical frame — keep the existing frame_first_seen_at so we can
        # measure how long the screen has been frozen.

        # Aliveness is verified by the caller (``get_tab_agent_status``) before
        # classification, so we avoid a redundant per-tab ``tmux has-session``
        # subprocess here — that check previously blocked the event loop on
        # every board refresh.

        def working_or_stale() -> tuple[AgentRuntimeStatus, str, Optional[str], Optional[datetime]]:
            # A live agent repaints its spinner/elapsed counter every second, so
            # the captured frame keeps changing. If working markers are showing
            # but the frame has been frozen past the staleness window, the agent
            # has stopped behind a lingering "working" frame — flag it for
            # attention instead of reporting it as working forever.
            if (
                frame_first_seen_at is not None
                and (now - frame_first_seen_at).total_seconds() >= _WORKING_FRAME_STALE_SECONDS
            ):
                return (
                    AgentRuntimeStatus.ATTENTION,
                    "Agent may be stuck",
                    "working indicator has not changed; agent appears stopped",
                    last_changed_at,
                )
            return (
                AgentRuntimeStatus.WORKING,
                "Working",
                "agent is processing",
                last_changed_at,
            )

        # Only inspect the bottom of the visible screen — the current prompt
        # area. Historical scrollback is ignored so that words like
        # "Reading"/"editing" from past activity can't drive classification.
        non_empty = [line.strip() for line in output.splitlines() if line.strip()]
        tail_lines = non_empty[-5:]
        status_tail_lines = non_empty[-10:]
        tail = "\n".join(tail_lines).lower()
        status_tail = "\n".join(status_tail_lines).lower()
        last_line = tail_lines[-1] if tail_lines else ""

        for pattern in _ATTENTION_TAIL_PATTERNS:
            if pattern in tail:
                return (
                    AgentRuntimeStatus.ATTENTION,
                    "Agent waiting for input",
                    "needs your response",
                    last_changed_at,
                )

        # A bare shell prompt on the last line means the agent has returned to
        # an idle prompt. This takes priority over working markers higher in
        # the scrollback (e.g. a lingering "esc to interrupt" from the
        # just-finished turn), so an agent that has finished is promptly
        # classified idle instead of lingering in "working".
        if _BARE_SHELL_PROMPT_RE.search(last_line):
            return (
                AgentRuntimeStatus.IDLE,
                "Idle",
                "shell prompt visible",
                last_changed_at,
            )

        # Current Codex keeps "? for shortcuts" and its composer visible even
        # during a turn. Its explicit live indicator must win over that chrome;
        # the prompt alone is not evidence of idle. Preserve attention/shell
        # precedence and the frozen-frame guard.
        if process.agent_type == AgentType.CODEX and codex_output_is_working(
            output, allow_resized=True
        ):
            return working_or_stale()

        # Claude Code / Codex idle hints ("? for shortcuts", "/ for commands")
        # on the bottom lines also mean the agent is idle and waiting for
        # input. Like the shell prompt, these take priority over working
        # markers in the scrollback above.
        for hint in _IDLE_TAIL_HINTS:
            if hint in tail:
                return (
                    AgentRuntimeStatus.IDLE,
                    "Idle",
                    "agent prompt visible",
                    last_changed_at,
                )

        # Preserve TraeX's existing idle-hint precedence.
        if process.agent_type == AgentType.TRAEX and codex_output_is_working(output):
            return working_or_stale()

        for pattern in _WORKING_TAIL_PATTERNS:
            if pattern in status_tail:
                return working_or_stale()

        if _CLAUDE_WORKING_STATUS_RE.search("\n".join(status_tail_lines)):
            return working_or_stale()

        if _CURSOR_WORKING_STATUS_RE.search("\n".join(status_tail_lines)):
            return working_or_stale()

        if foreground_command and foreground_command in {
            "claude",
            "codex",
            "traex",
            "agent",
            # agyx execs the real agy binary, so the foreground process is agy.
            "agyx",
            "agy",
        }:
            return (
                AgentRuntimeStatus.IDLE,
                "Idle",
                f"{foreground_command} is waiting",
                last_changed_at,
            )

        return (
            AgentRuntimeStatus.IDLE,
            "Idle",
            "no activity indicators",
            last_changed_at,
        )

    def mark_tab_viewed(self, tab_id: str) -> bool:
        """Record that the user opened this tab (clears its unread flag).

        Returns True if the tab exists, False otherwise.
        """
        process = self.processes.get(tab_id)
        if process is None:
            return False
        # Use aware UTC so it compares cleanly with the event stream's
        # created_at (which is datetime.now(timezone.utc)).
        process.last_viewed_at = self._runtime.datetime.now(timezone.utc)
        self._save_state()
        return True

    async def _stream_summary(self, process: TTYDProcess) -> "Optional[StreamSummary]":
        """Cached stream summary (SQLite-authoritative with legacy JSONL fallback)."""
        from ...agent_stream.store import AgentStreamStore

        store = AgentStreamStore(
            *tab_stream_identity(process.tab_id, process.workspace_id, process.managed_session_id)
        )
        try:
            return await store.stream_summary()
        except Exception as e:  # pragma: no cover - defensive, best effort only
            logger.debug(f"Unable to read stream summary for tab {process.tab_id}: {e}")
            return None

    async def _reply_excerpt(self, process: TTYDProcess) -> "Optional[ReplyExcerpt]":
        """Newest assistant text for this tab, reused until the stream grows."""
        summary = await self._stream_summary(process)
        return summary.excerpt if summary is not None else None

    def _build_active_wait_index(self) -> Dict[str, Tuple[str, Optional[datetime]]]:
        """Index tabs whose active Goal or auto-waking Hub subagent keeps them working."""
        active: Dict[str, Tuple[str, Optional[datetime]]] = {}
        try:
            from ... import goal_run as goal_run_module

            controller = getattr(goal_run_module, "goal_run_controller", None)
            store = getattr(controller, "store", None)
            if store is not None and hasattr(store, "active_wait_by_tab"):
                active.update(store.active_wait_by_tab())
        except Exception:
            pass

        try:
            from ...subagent_parent_notify import active_parent_wait_by_tab

            for tab_id, entry in active_parent_wait_by_tab().items():
                active.setdefault(tab_id, entry)
        except Exception:
            pass

        try:
            from ....api.routes.agent_stream import messages as messages_module

            inbox = getattr(messages_module, "_inbox", None)
            if inbox is not None and not getattr(inbox, "_closing", False):
                for msg in list(getattr(inbox, "messages", {}).values()):
                    if (
                        getattr(msg, "kind", None) == "subagent_result"
                        and getattr(msg, "state", None) in {"queued", "dispatching", "accepted"}
                        and msg.tab_id not in active
                    ):
                        active[msg.tab_id] = (
                            "Delivering sub-agent result",
                            getattr(msg, "updated_at", None) or getattr(msg, "created_at", None),
                        )
        except Exception:
            pass

        return active

    def _build_open_task_review_index(
        self,
    ) -> tuple[Dict[str, Tuple[bool, list[str]]], Dict[str, Tuple[bool, list[str]]]]:
        """Index non-terminal workspace tasks once per batch status poll."""
        from ....models.schemas import TaskExecutionControl, WorkspaceTaskStatus
        from ...mr_status_cache import extract_codebase_mr_urls

        by_tab_id: Dict[str, Tuple[bool, list[str]]] = {}
        by_session_id: Dict[str, Tuple[bool, list[str]]] = {}
        try:
            from ... import workspace_manager

            for task in list(getattr(workspace_manager, "tasks", {}).values()):
                if task.status in {
                    WorkspaceTaskStatus.DONE,
                    WorkspaceTaskStatus.FAILED,
                }:
                    continue
                is_review = task.status == WorkspaceTaskStatus.REVIEW
                lp = task.latest_progress
                texts: list[Optional[str]] = [
                    *(lp.artifact_refs if lp else []),
                    lp.summary if lp else None,
                ]
                urls = extract_codebase_mr_urls(texts)
                if (
                    task.execution_control == TaskExecutionControl.INITIATOR
                    and task.source
                    and task.source.tab_id
                ):
                    prev_rev, prev_urls = by_tab_id.get(task.source.tab_id, (False, []))
                    merged_urls = list(prev_urls)
                    for url in urls:
                        if url not in merged_urls:
                            merged_urls.append(url)
                    by_tab_id[task.source.tab_id] = (prev_rev or is_review, merged_urls)
                if task.session_id:
                    prev_rev, prev_urls = by_session_id.get(task.session_id, (False, []))
                    merged_urls = list(prev_urls)
                    for url in urls:
                        if url not in merged_urls:
                            merged_urls.append(url)
                    by_session_id[task.session_id] = (prev_rev or is_review, merged_urls)
        except Exception:
            pass
        return by_tab_id, by_session_id

    def _derive_tab_review_projection(
        self,
        process: TTYDProcess,
        summary: "Optional[StreamSummary]",
        *,
        effective_activity_at: Optional[datetime] = None,
        sampled_at: Optional[datetime] = None,
        open_task_index: Optional[
            tuple[Dict[str, Tuple[bool, list[str]]], Dict[str, Tuple[bool, list[str]]]]
        ] = None,
    ) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """Project calm review status (open MR, task in review, or active <= 4h) without blocking."""
        if process.subagent_id or process.parent_tab_id:
            return None, None, None
        from ....models.schemas import TaskExecutionControl, WorkspaceTaskStatus
        from ...mr_status_cache import (
            extract_codebase_mr_urls,
            format_mr_badge_label,
            mr_short_label,
            mr_status_cache,
        )

        candidate_urls: list[str] = []
        has_task_in_review = False
        has_linked_open_task = False
        if open_task_index is not None:
            by_tab_id, by_session_id = open_task_index
            tab_entry = by_tab_id.get(process.tab_id)
            if tab_entry is not None:
                has_linked_open_task = True
                if tab_entry[0]:
                    has_task_in_review = True
                for url in tab_entry[1]:
                    if url not in candidate_urls:
                        candidate_urls.append(url)
            if process.managed_session_id:
                sess_entry = by_session_id.get(process.managed_session_id)
                if sess_entry is not None:
                    has_linked_open_task = True
                    if sess_entry[0]:
                        has_task_in_review = True
                    for url in sess_entry[1]:
                        if url not in candidate_urls:
                            candidate_urls.append(url)
        else:
            try:
                from ... import workspace_manager

                for task in list(getattr(workspace_manager, "tasks", {}).values()):
                    if task.status in {
                        WorkspaceTaskStatus.DONE,
                        WorkspaceTaskStatus.FAILED,
                    }:
                        continue
                    matched = bool(
                        (
                            task.execution_control == TaskExecutionControl.INITIATOR
                            and task.source
                            and task.source.tab_id == process.tab_id
                        )
                        or (
                            process.managed_session_id
                            and task.session_id == process.managed_session_id
                        )
                    )
                    if not matched:
                        continue
                    has_linked_open_task = True
                    if task.status == WorkspaceTaskStatus.REVIEW:
                        has_task_in_review = True
                    lp = task.latest_progress
                    texts: list[Optional[str]] = [
                        *(lp.artifact_refs if lp else []),
                        lp.summary if lp else None,
                    ]
                    for url in extract_codebase_mr_urls(texts):
                        if url not in candidate_urls:
                            candidate_urls.append(url)
            except Exception:
                pass

        if summary is not None and summary.assistant_mr_urls:
            tab_name = (process.name or "").lower()
            for url in summary.assistant_mr_urls:
                iid = mr_short_label(url).lstrip("!")
                if (
                    summary.has_delivery_mutation
                    or has_linked_open_task
                    or (iid and iid in tab_name)
                ):
                    if url not in candidate_urls:
                        candidate_urls.append(url)

        snapshots = mr_status_cache.observe(candidate_urls) if candidate_urls else {}
        open_urls = [
            url
            for url in candidate_urls
            if (snap := snapshots.get(url)) is not None and snap.state == "open"
        ]
        if open_urls:
            return "mr_open", format_mr_badge_label(open_urls), open_urls[0]
        all_confirmed_merged = bool(candidate_urls) and all(
            (snap := snapshots.get(url)) is not None and snap.state == "merged"
            for url in candidate_urls
        )
        if has_task_in_review and not all_confirmed_merged:
            return "task_review", "In review", None

        activity_dt = effective_activity_at or getattr(process, "created_at", None)
        if isinstance(activity_dt, datetime):
            ref_dt = (
                sampled_at
                if isinstance(sampled_at, datetime)
                else self._runtime.datetime.now(timezone.utc)
            )
            if ref_dt.timestamp() - activity_dt.timestamp() <= _RECENT_ACTIVE_REVIEW_SECONDS:
                return "recent_active", None, None
        return None, None, None

    def _is_completed_at_unread(
        self, process: TTYDProcess, completed_at_str: Optional[str]
    ) -> bool:
        if completed_at_str is None:
            return False
        try:
            completed_at = self._runtime.datetime.fromisoformat(completed_at_str)
        except ValueError:
            return False
        if process.last_viewed_at is None:
            return True
        return completed_at > process.last_viewed_at

    async def compute_tab_unread(self, process: TTYDProcess) -> bool:
        """Return True when the tab's latest completed turn is unread.

        A turn that completed after the user's ``last_viewed_at`` is unread;
        a tab that has never been viewed is unread once it has a completed turn.
        """
        # Deferred import to avoid a circular import (agent_stream is a
        # sibling service; the fork code at the top of this file does the same).
        from ...agent_stream.store import AgentStreamStore

        store = AgentStreamStore(
            *tab_stream_identity(process.tab_id, process.workspace_id, process.managed_session_id)
        )
        completed_at_str = await store.latest_turn_completed_at()
        return self._is_completed_at_unread(process, completed_at_str)

    async def compute_tabs_unread(self, processes: Iterable[TTYDProcess]) -> Dict[str, bool]:
        """Batch-compute unread flags for ``list_tabs`` in one SQLite read pass."""
        proc_list = list(processes)
        if not proc_list:
            return {}
        if (
            "compute_tab_unread" in self.__dict__
            or type(self).compute_tab_unread is not ManagerStatusMixin.compute_tab_unread
        ):
            return {proc.tab_id: await self.compute_tab_unread(proc) for proc in proc_list}

        from ...agent_stream.store import (
            AgentStreamStore,
            _complete_io,
            read_latest_turn_completed_batch_sync,
        )

        paths_by_tab: Dict[str, Path] = {}
        proc_by_tab: Dict[str, TTYDProcess] = {}
        for proc in proc_list:
            proc_by_tab[proc.tab_id] = proc
            paths_by_tab[proc.tab_id] = AgentStreamStore(
                *tab_stream_identity(proc.tab_id, proc.workspace_id, proc.managed_session_id)
            ).path

        resolved, legacy_unimported = await _complete_io(
            read_latest_turn_completed_batch_sync, paths_by_tab
        )
        result: Dict[str, bool] = {
            tab_id: self._is_completed_at_unread(proc_by_tab[tab_id], completed_at_str)
            for tab_id, completed_at_str in resolved.items()
        }
        for tab_id in legacy_unimported:
            result[tab_id] = await self.compute_tab_unread(proc_by_tab[tab_id])
        return result

    async def get_tab_agent_status(
        self,
        tab_id: str,
        use_cache: bool = True,
        live_sessions: Optional[set[str]] = None,
        *,
        foreground_commands: Optional[Dict[str, Optional[str]]] = None,
        preloaded_summaries: Optional[Dict[str, Optional["StreamSummary"]]] = None,
        binary_available: Optional[Dict[AgentType, bool]] = None,
        capture_semaphore: Optional[asyncio.Semaphore] = None,
        open_task_index: Optional[
            tuple[Dict[str, Tuple[bool, list[str]]], Dict[str, Tuple[bool, list[str]]]]
        ] = None,
        active_wait_index: Optional[Dict[str, Tuple[str, Optional[datetime]]]] = None,
    ) -> Optional[TerminalAgentStatus]:
        """Get a best-effort terminal agent status for one tab.

        When ``live_sessions`` is provided (a snapshot of live tmux session
        names from a single ``tmux list-sessions`` call), tmux existence is
        checked against that set instead of spawning a per-tab subprocess.
        """
        process = self.processes.get(tab_id)
        if not process:
            return None

        sampled_at = self._runtime.datetime.now(timezone.utc)
        if (
            process.session_kind == SessionKind.CHAT
            and process.cursor_transport != "terminal_transcript"
        ):
            # Deferred import: the agent_stream package imports this manager's
            # module graph, so a module-level import would be circular. The
            # inbox wording lives next to the tool labels that use it.
            from ...agent_stream.activity_labels import (
                IDLE_DETAIL,
                UNCERTAIN_DELIVERY_DETAIL,
            )
            from ...managed_chat import _maso_delivery_uncertain_for_ids

            native = self._runtime.get_tab_native_runtime_snapshot(tab_id)
            # Producers older than the inbox contract pass a bare snapshot, so
            # read every new field defensively instead of assuming it exists.
            pending_question = bool(getattr(native, "pending_question", False)) if native else False
            activity = getattr(native, "activity", None) if native else None
            activity_since = getattr(native, "activity_since", None) if native else None
            if native is None:
                if _maso_delivery_uncertain_for_ids(
                    *tab_stream_identity(
                        process.tab_id, process.workspace_id, process.managed_session_id
                    )
                ):
                    native_runtime_status = AgentRuntimeStatus.ATTENTION
                    native_detail = UNCERTAIN_DELIVERY_DETAIL
                else:
                    if binary_available is not None and process.agent_type in binary_available:
                        is_bin_available = binary_available[process.agent_type]
                    else:
                        is_bin_available = self._runtime.native_provider_binary_available(
                            process.agent_type
                        )
                        if binary_available is not None:
                            binary_available[process.agent_type] = is_bin_available
                    if is_bin_available:
                        native_runtime_status = AgentRuntimeStatus.IDLE
                        native_detail = IDLE_DETAIL
                    else:
                        native_runtime_status = AgentRuntimeStatus.OFFLINE
                        native_detail = "native provider binary is unavailable"
            else:
                native_runtime_status = native.status
                native_detail = native.detail
            if native_runtime_status == AgentRuntimeStatus.IDLE and not pending_question:
                resolved_waits = (
                    active_wait_index
                    if active_wait_index is not None
                    else self._build_active_wait_index()
                )
                active_wait = resolved_waits.get(tab_id)
                if active_wait is not None:
                    wait_label, wait_since = active_wait
                    native_runtime_status = AgentRuntimeStatus.WORKING
                    native_detail = wait_label
                    activity = wait_label
                    activity_since = wait_since
            native_status_text = {
                AgentRuntimeStatus.IDLE: "Idle",
                AgentRuntimeStatus.WORKING: "Working",
                AgentRuntimeStatus.ATTENTION: "Needs attention",
                AgentRuntimeStatus.OFFLINE: "Offline",
            }[native_runtime_status]
            # A turn that is merely streaming shows the previous answer and
            # would rescan a growing file on every poll, so its excerpt read is
            # skipped and the activity line speaks for it. A turn that is ALSO
            # blocked on a question is the top "Waiting for your answer" row:
            # that row keeps its preview.
            if native_runtime_status == AgentRuntimeStatus.WORKING and not pending_question:
                summary = None
            elif preloaded_summaries is not None and tab_id in preloaded_summaries:
                summary = preloaded_summaries[tab_id]
            else:
                summary = await self._stream_summary(process)
            excerpt = summary.excerpt if summary is not None else None
            effective_activity_at = (
                activity_since
                if native_runtime_status == AgentRuntimeStatus.WORKING
                and activity_since is not None
                else (
                    summary.last_activity_at
                    if summary is not None and summary.last_activity_at is not None
                    else (excerpt.written_at if excerpt is not None else activity_since)
                )
            )
            review_state: Optional[str] = None
            review_label: Optional[str] = None
            review_url: Optional[str] = None
            if native_runtime_status == AgentRuntimeStatus.IDLE and not pending_question:
                review_state, review_label, review_url = self._derive_tab_review_projection(
                    process,
                    summary,
                    effective_activity_at=effective_activity_at,
                    sampled_at=sampled_at,
                    open_task_index=open_task_index,
                )
            return TerminalAgentStatus(
                tab_id=process.tab_id,
                tab_name=process.name,
                agent_type=process.agent_type,
                status=native_runtime_status,
                status_text=native_status_text,
                detail=native_detail,
                tmux_session=process.tmux_session,
                last_changed_at=None,
                sampled_at=sampled_at,
                pending_question=pending_question,
                activity=activity,
                activity_since=activity_since,
                last_reply_excerpt=excerpt.text if excerpt else None,
                last_reply_at=excerpt.written_at if excerpt else None,
                last_activity_at=effective_activity_at,
                review_state=review_state,  # type: ignore[arg-type]
                review_label=review_label,
                review_url=review_url,
            )

        cached = self._status_cache.get(tab_id)
        if (
            use_cache
            and cached
            and (sampled_at.timestamp() - cached.sampled_at.timestamp()) < _STATUS_CACHE_TTL_SECONDS
        ):
            return cached

        if live_sessions is not None:
            session_alive = process.tmux_session in live_sessions
        else:
            session_alive = await self._runtime._tmux_session_exists_async(process.tmux_session)
        if not session_alive:
            status = TerminalAgentStatus(
                tab_id=process.tab_id,
                tab_name=process.name,
                agent_type=process.agent_type,
                status=AgentRuntimeStatus.OFFLINE,
                status_text="Offline",
                detail="tmux session is not available",
                tmux_session=process.tmux_session,
                last_changed_at=None,
                sampled_at=sampled_at,
            )
            self._status_cache[tab_id] = status
            return status

        from ..process.capture import ProcessCaptureMixin

        can_pass_known_alive = (
            live_sessions is not None
            and "capture_history" not in process.__dict__
            and "_capture_local_history" not in process.__dict__
            and type(process).capture_history is ProcessCaptureMixin.capture_history
            and type(process)._capture_local_history is ProcessCaptureMixin._capture_local_history
        )
        try:
            if capture_semaphore is not None:
                async with capture_semaphore:
                    raw_output = (
                        await process.capture_history(lines=120, known_alive=True)
                        if can_pass_known_alive
                        else await process.capture_history(lines=120)
                    )
            else:
                raw_output = (
                    await process.capture_history(lines=120, known_alive=True)
                    if can_pass_known_alive
                    else await process.capture_history(lines=120)
                )
        except Exception as e:
            logger.debug(f"Unable to capture status output for tab {tab_id}: {e}")
            raw_output = ""

        can_use_batched_fg = (
            foreground_commands is not None
            and "capture_foreground_command" not in process.__dict__
            and type(process).capture_foreground_command
            is ProcessCaptureMixin.capture_foreground_command
        )
        if can_use_batched_fg and foreground_commands is not None:
            foreground_command = foreground_commands.get(process.tmux_session)
        else:
            foreground_command = await process.capture_foreground_command()
        output = _ANSI_ESCAPE_RE.sub("", raw_output)
        output_hash = hashlib.sha256(output.encode("utf-8", errors="ignore")).hexdigest()
        runtime_status, status_text, detail, last_changed_at = self._classify_agent_status(
            process,
            output,
            output_hash,
            foreground_command,
        )

        status = TerminalAgentStatus(
            tab_id=process.tab_id,
            tab_name=process.name,
            agent_type=process.agent_type,
            status=runtime_status,
            status_text=status_text,
            detail=detail,
            tmux_session=process.tmux_session,
            last_changed_at=last_changed_at,
            sampled_at=sampled_at,
        )
        self._status_cache[tab_id] = status
        return status

    async def list_tab_agent_statuses(
        self,
        tab_ids: Optional[Iterable[str]] = None,
    ) -> list[TerminalAgentStatus]:
        """List best-effort terminal agent statuses in tab order.

        With no explicit ``tab_ids`` the snapshot matches ``list_tabs``:
        archived tabs are skipped. They have no runtime and exposing them here
        makes the sidebar's status poll see "unknown new tabs" every cycle,
        forcing a full tab-list refresh. Callers that pass ``tab_ids``
        explicitly (e.g. the workspace monitor) control their own sampling.
        """
        if tab_ids is None:
            ordered_ids = [
                tab_id
                for tab_id in self._tab_order
                if tab_id in self.processes and not self.processes[tab_id].archived
            ]
            ordered_ids.extend(
                tab_id
                for tab_id, process in self.processes.items()
                if tab_id not in ordered_ids and not process.archived
            )
        else:
            seen: set[str] = set()
            ordered_ids = []
            for tab_id in tab_ids:
                if tab_id in self.processes and tab_id not in seen:
                    ordered_ids.append(tab_id)
                    seen.add(tab_id)

        if not ordered_ids:
            return []

        if (
            "get_tab_agent_status" in self.__dict__
            or type(self).get_tab_agent_status is not ManagerStatusMixin.get_tab_agent_status
        ):
            live_sessions = await self._runtime._tmux_list_sessions()
            results = await asyncio.gather(
                *(
                    self.get_tab_agent_status(tab_id, live_sessions=live_sessions)
                    for tab_id in ordered_ids
                )
            )
            return [status for status in results if status]

        sampled_now = self._runtime.datetime.now(timezone.utc)
        needs_tmux_probe = False
        chat_summary_paths: Dict[str, Path] = {}
        can_batch_summaries = (
            "_stream_summary" not in self.__dict__
            and type(self)._stream_summary is ManagerStatusMixin._stream_summary
        )
        if can_batch_summaries:
            from ...agent_stream.store import AgentStreamStore

        active_wait_index = self._build_active_wait_index()
        for tab_id in ordered_ids:
            proc = self.processes.get(tab_id)
            if proc is None:
                continue
            if (
                proc.session_kind == SessionKind.CHAT
                and proc.cursor_transport != "terminal_transcript"
            ):
                if can_batch_summaries:
                    native = self._runtime.get_tab_native_runtime_snapshot(tab_id)
                    pending_q = (
                        bool(getattr(native, "pending_question", False)) if native else False
                    )
                    promoted_working = (
                        native is not None
                        and native.status == AgentRuntimeStatus.IDLE
                        and not pending_q
                        and tab_id in active_wait_index
                    )
                    if (
                        native is None or native.status != AgentRuntimeStatus.WORKING or pending_q
                    ) and not promoted_working:
                        chat_summary_paths[tab_id] = AgentStreamStore(
                            *tab_stream_identity(
                                proc.tab_id, proc.workspace_id, proc.managed_session_id
                            )
                        ).path
            else:
                cached = self._status_cache.get(tab_id)
                if (
                    cached is None
                    or (sampled_now.timestamp() - cached.sampled_at.timestamp())
                    >= _STATUS_CACHE_TTL_SECONDS
                ):
                    needs_tmux_probe = True

        list_sessions_fn = self._runtime._tmux_list_sessions
        is_default_list_sessions = (
            getattr(list_sessions_fn, "__name__", "") == "_tmux_list_sessions"
            and getattr(list_sessions_fn, "__module__", "") == "claude_hub.services.ttyd_manager"
        )
        foreground_commands: Optional[Dict[str, Optional[str]]] = None
        if not needs_tmux_probe and is_default_list_sessions:
            live_sessions = set()
            foreground_commands = {}
        elif is_default_list_sessions:
            from ..tmux_control import _tmux_list_session_panes

            live_sessions, foreground_commands = await _tmux_list_session_panes(self._runtime)
        else:
            live_sessions = await list_sessions_fn()

        preloaded_summaries: Optional[Dict[str, Optional["StreamSummary"]]] = None
        if chat_summary_paths:
            from ...agent_stream.store import _complete_io, read_stream_summaries_batch_sync

            try:
                preloaded_summaries = await _complete_io(
                    read_stream_summaries_batch_sync, chat_summary_paths
                )
            except Exception as e:  # pragma: no cover - defensive fallback
                logger.debug(f"Unable to batch-read stream summaries: {e}")
                preloaded_summaries = None

        binary_available: Dict[AgentType, bool] = {}
        capture_semaphore = asyncio.Semaphore(16)
        open_task_index = self._build_open_task_review_index()
        results = await asyncio.gather(
            *(
                self.get_tab_agent_status(
                    tab_id,
                    live_sessions=live_sessions,
                    foreground_commands=foreground_commands,
                    preloaded_summaries=preloaded_summaries,
                    binary_available=binary_available,
                    capture_semaphore=capture_semaphore,
                    open_task_index=open_task_index,
                    active_wait_index=active_wait_index,
                )
                for tab_id in ordered_ids
            )
        )
        return [status for status in results if status]
