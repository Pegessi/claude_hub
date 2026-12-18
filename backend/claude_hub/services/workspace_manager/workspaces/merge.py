"""Lossless multi-workspace merge with dry-run manifest and strict cwd isolation."""

from __future__ import annotations

import json
import os
import shutil
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from claude_hub.models import (
    AgentRuntimeStatus,
    ManagedSession,
    ManagedSessionStatus,
    Workspace,
    WorkspaceMergePlan,
    WorkspaceMergeSourceSummary,
    WorkspaceTaskStatus,
)
from claude_hub.services.agent_stream.tailer import (
    get_native_runtime_snapshot,
    stop_session_stream,
)
from claude_hub.services.feedback_automation import FeedbackAutomationStore
from claude_hub.services.local_storage import connection, retire_namespace, storage_location
from claude_hub.services.workspace_identity import (
    is_broad_parent_workspace_path,
    resolve_path,
)
from claude_hub.services.workspace_manager._base import _WorkspaceManagerBase
from claude_hub.services.workspace_manager._constants import *  # noqa: F401,F403


def _candidate_member_paths_for_source(
    target_path: Path,
    existing_members: set[Path],
    source: Workspace,
) -> list[str]:
    """Return non-broad-parent repo paths from ``source`` to attach to ``target``."""
    added: list[str] = []
    seen = {target_path, *existing_members}
    for raw in [source.path, *source.member_paths]:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            resolved = resolve_path(text)
        except OSError:
            continue
        if resolved in seen or is_broad_parent_workspace_path(resolved):
            continue
        seen.add(resolved)
        added.append(str(resolved))
    return added


def _count_workspace_streams(state_root: Path, workspace_id: str) -> int:
    """Count persisted agent stream entries under ``workspaces/<workspace_id>/agent_streams/``."""
    marker = state_root / workspace_id / "agent_streams" / ".probe"
    database, prefix = storage_location(marker)
    prefix = prefix.removesuffix(".probe")
    if not database.exists():
        return 0
    with connection(marker) as db:
        row = db.execute(
            "SELECT COUNT(*) FROM streams WHERE substr(name, 1, ?) = ?",
            (len(prefix), prefix),
        ).fetchone()
        return int(row[0]) if row else 0


def _session_is_actively_working(session: ManagedSession) -> bool:
    """True when ``session`` currently has an active or spawning turn."""
    if session.archived:
        return False
    if session.status in {ManagedSessionStatus.SPAWNING, ManagedSessionStatus.WORKING}:
        return True
    if session.runtime_status == AgentRuntimeStatus.WORKING:
        return True
    if session.pending_call_ids or session.processing_call_ids:
        return True
    snapshot = get_native_runtime_snapshot(session.id)
    return snapshot is not None and snapshot.status == AgentRuntimeStatus.WORKING


def _move_directory_entries(src_dir: Path, dst_dir: Path) -> None:
    """Move non-colliding on-disk sidecar files/subdirectories from ``src_dir`` to ``dst_dir``."""
    if not src_dir.is_dir():
        return
    dst_dir.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src_dir.iterdir()):
        target = dst_dir / entry.name
        if target.exists():
            continue
        shutil.move(str(entry), str(target))


def _migrate_workspace_streams(
    state_root: Path,
    source_workspace_id: str,
    target_workspace_id: str,
) -> int:
    """Repoint persisted SQLite streams, agent_stream documents (.cursor.json/.edit-bak), and disk sidecars."""
    src_marker = state_root / source_workspace_id / "agent_streams" / ".probe"
    dst_marker = state_root / target_workspace_id / "agent_streams" / ".probe"
    database, src_prefix = storage_location(src_marker)
    _, dst_prefix = storage_location(dst_marker)
    src_prefix = src_prefix.removesuffix(".probe")
    dst_prefix = dst_prefix.removesuffix(".probe")
    moved = 0
    if database.exists():
        with connection(src_marker) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT id, name FROM streams WHERE substr(name, 1, ?) = ?",
                (len(src_prefix), src_prefix),
            ).fetchall()
            for stream_id, stream_name in rows:
                suffix = stream_name[len(src_prefix) :]
                next_name = dst_prefix + suffix
                collision = db.execute(
                    "SELECT id FROM streams WHERE name = ?", (next_name,)
                ).fetchone()
                if collision is not None:
                    continue
                db.execute("UPDATE streams SET name = ? WHERE id = ?", (next_name, stream_id))
                moved += 1

            # Migrate SQLite-backed agent_streams documents (.cursor.json, .edit-bak, etc.)
            # before retire_namespace runs so tailers retain exact transcript offsets.
            doc_rows = db.execute(
                "SELECT name FROM documents WHERE substr(name, 1, ?) = ?",
                (len(src_prefix), src_prefix),
            ).fetchall()
            for (doc_name,) in doc_rows:
                suffix = doc_name[len(src_prefix) :]
                next_doc_name = dst_prefix + suffix
                collision = db.execute(
                    "SELECT 1 FROM documents WHERE name = ?", (next_doc_name,)
                ).fetchone()
                if collision is not None:
                    continue
                db.execute(
                    "UPDATE documents SET name = ? WHERE name = ?",
                    (next_doc_name, doc_name),
                )
                db.execute(
                    "UPDATE document_rows SET name = ? WHERE name = ?",
                    (next_doc_name, doc_name),
                )

    # Migrate on-disk sidecars (.managed-delivery.json, .maso-delivery.json, .fork-seed.json, attachments)
    # and archived task records.
    _move_directory_entries(
        state_root / source_workspace_id / "agent_streams",
        state_root / target_workspace_id / "agent_streams",
    )
    _move_directory_entries(
        state_root / source_workspace_id / "task_records",
        state_root / target_workspace_id / "task_records",
    )
    return moved


def _migrate_feedback_chat_corrections(
    state_root: Path,
    source_workspace_id: str,
    target_workspace_id: str,
) -> int:
    """Copy source chat-correction evidence into target with updated workspace_id."""
    src_dir = state_root / source_workspace_id / "feedback" / "chat-corrections"
    if not src_dir.is_dir():
        return 0
    dst_dir = state_root / target_workspace_id / "feedback" / "chat-corrections"
    dst_dir.mkdir(parents=True, exist_ok=True)
    moved = 0
    for entry in sorted(src_dir.glob("chat-*.json")):
        dst_path = dst_dir / entry.name
        if dst_path.exists():
            continue
        try:
            stat = entry.stat()
            payload = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        payload["workspace_id"] = target_workspace_id
        tmp_path = dst_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(dst_path)
        try:
            os.utime(dst_path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        except OSError:
            pass
        moved += 1
    return moved


def _reconcile_target_feedback_scan_cursor(
    state_root: Path,
    target_workspace_id: str,
    source_workspace_ids: set[str],
    now: Any,
) -> None:
    """Ensure target's FeedbackAutomationStore scan_cursor stays scoped to target."""
    auto_path = state_root / target_workspace_id / "feedback" / "automation.json"
    if not auto_path.exists():
        return
    controls = FeedbackAutomationStore(state_root)
    state = controls.state(target_workspace_id, now)
    cursor = (state.scan_cursor or "").strip()
    if not cursor:
        return
    target_dir = state_root / target_workspace_id
    target_prefixes = {str(target_dir) + os.sep, str(target_dir.resolve()) + os.sep}
    source_prefixes = tuple(
        prefix
        for sid in source_workspace_ids
        for prefix in (
            str(state_root / sid) + os.sep,
            str((state_root / sid).resolve()) + os.sep,
        )
    )
    if cursor.startswith(source_prefixes) or not cursor.startswith(tuple(target_prefixes)):
        state.scan_cursor = ""
        controls.save(target_workspace_id, state)


def _same_workspace_root(first_path: str, second_path: str) -> bool:
    """Return True when two workspace root paths resolve to the exact same directory."""
    try:
        return resolve_path(first_path) == resolve_path(second_path)
    except OSError:
        return first_path == second_path


def _migrate_task_mailbox_events(
    task_mailbox: Any,
    source_workspace_id: str,
    target_workspace_id: str,
) -> int:
    """Append source workspace mailbox events onto target with monotonic sequences."""
    src_events = list(task_mailbox._events.pop(source_workspace_id, []) or [])
    src_calls = dict(task_mailbox._call_index.pop(source_workspace_id, {}) or {})
    task_mailbox._next_seq.pop(source_workspace_id, None)
    if not src_events and not src_calls:
        return 0

    target_events = task_mailbox._events.setdefault(target_workspace_id, [])
    target_calls = task_mailbox._call_index.setdefault(target_workspace_id, {})
    next_seq = task_mailbox._workspace_max_sequence(target_workspace_id) + 1
    seq_map: dict[int, int] = {}
    reparented = []
    for event in sorted(src_events, key=lambda item: item.sequence):
        new_seq = next_seq
        next_seq += 1
        seq_map[event.sequence] = new_seq
        reparented.append(
            event.model_copy(
                update={
                    "workspace_id": target_workspace_id,
                    "sequence": new_seq,
                }
            )
        )
    target_events.extend(reparented)
    task_mailbox._next_seq[target_workspace_id] = next_seq

    by_new_seq = {item.sequence: item for item in reparented}
    for call_id, record in src_calls.items():
        if call_id in target_calls:
            continue
        cloned = dict(record)
        old_ev = cloned.get("event")
        if old_ev is not None and hasattr(old_ev, "sequence"):
            mapped = by_new_seq.get(seq_map.get(old_ev.sequence, -1))
            if mapped is not None:
                cloned["event"] = mapped
        target_calls[call_id] = cloned
    return len(reparented)


class _WorkspaceMergeMixin(_WorkspaceManagerBase):
    def _resolve_merge_inputs(
        self,
        source_workspace_ids: list[str],
        target_workspace_id: str,
    ) -> tuple[Workspace, list[Workspace]]:
        target = self.workspaces.get(target_workspace_id)
        if target is None:
            raise KeyError(f"Target workspace not found: {target_workspace_id}")
        dedup_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in source_workspace_ids:
            sid = str(raw_id or "").strip()
            if not sid:
                continue
            if sid == target_workspace_id:
                raise ValueError("Source workspace list must not include target_workspace_id")
            if sid in seen:
                continue
            if sid not in self.workspaces:
                raise KeyError(f"Source workspace not found: {sid}")
            candidate = self.workspaces[sid]
            if candidate.target != target.target:
                raise ValueError(
                    f"Cannot merge {candidate.target.value} workspace {candidate.name} "
                    f"into {target.target.value} workspace {target.name}"
                )
            seen.add(sid)
            dedup_ids.append(sid)
        if not dedup_ids:
            raise ValueError("At least one source workspace is required")
        return target, [self.workspaces[sid] for sid in dedup_ids]

    def _build_merge_plan(
        self,
        target: Workspace,
        sources: list[Workspace],
        *,
        dry_run: bool,
        applied: bool,
    ) -> WorkspaceMergePlan:
        target_path = resolve_path(target.path)
        accumulated_members: list[str] = list(target.member_paths)
        accumulated_set: set[Path] = {resolve_path(p) for p in accumulated_members}
        summaries: list[WorkspaceMergeSourceSummary] = []
        warnings: list[str] = []
        all_tabs = list(ttyd_manager.processes.values())

        for source in sources:
            added_members = _candidate_member_paths_for_source(target_path, accumulated_set, source)
            for path_str in added_members:
                accumulated_members.append(path_str)
                accumulated_set.add(resolve_path(path_str))

            src_tasks = [t for t in self.tasks.values() if t.workspace_id == source.id]
            src_sessions = [s for s in self.sessions.values() if s.workspace_id == source.id]
            src_reports = [r for r in self.reports.values() if r.workspace_id == source.id]
            src_tabs = [p for p in all_tabs if p.workspace_id == source.id]
            src_events = list(self.task_mailbox._events.get(source.id, []))
            src_streams = _count_workspace_streams(self._runtime_state_root, source.id)
            try:
                src_lessons = len(
                    self._feedback_store().list_lessons(source.id, include_inactive=True)
                )
            except Exception:
                src_lessons = 0
            active_working = [s.id for s in src_sessions if _session_is_actively_working(s)]
            if active_working:
                warnings.append(
                    f"Source workspace {source.name} ({source.id}) has "
                    f"{len(active_working)} active working session(s): {', '.join(active_working)}"
                )
            if is_broad_parent_workspace_path(source.path):
                non_done_unpinned = sum(
                    1
                    for t in src_tasks
                    if t.status != WorkspaceTaskStatus.DONE and not t.cwd and not t.worktree_path
                )
                extra = (
                    f" {non_done_unpinned} non-done task(s) without an explicit repo cwd will keep "
                    f"cwd={source.path} so they fail closed instead of running in {target.path}."
                    if non_done_unpinned and not _same_workspace_root(source.path, target.path)
                    else ""
                )
                warnings.append(
                    f"Source workspace {source.name} ({source.id}) has broad parent path "
                    f"{source.path}; omitted from target member_paths to prevent over-absorption."
                    f"{extra}"
                )

            summaries.append(
                WorkspaceMergeSourceSummary(
                    workspace_id=source.id,
                    name=source.name,
                    path=source.path,
                    task_count=len(src_tasks),
                    session_count=len(src_sessions),
                    report_count=len(src_reports),
                    tab_count=len(src_tabs),
                    stream_count=src_streams,
                    task_event_count=len(src_events),
                    lesson_count=src_lessons,
                    added_member_paths=added_members,
                    active_working_sessions=active_working,
                )
            )

        return WorkspaceMergePlan(
            dry_run=dry_run,
            applied=applied,
            target_workspace_id=target.id,
            target_workspace_name=target.name,
            target_path=target.path,
            target_member_paths=accumulated_members,
            sources=summaries,
            total_tasks=sum(s.task_count for s in summaries),
            total_sessions=sum(s.session_count for s in summaries),
            total_reports=sum(s.report_count for s in summaries),
            total_tabs=sum(s.tab_count for s in summaries),
            total_streams=sum(s.stream_count for s in summaries),
            total_task_events=sum(s.task_event_count for s in summaries),
            total_lessons=sum(s.lesson_count for s in summaries),
            warnings=warnings,
        )

    async def merge_workspaces(
        self,
        source_workspace_ids: list[str],
        target_workspace_id: str,
        *,
        dry_run: bool = True,
    ) -> WorkspaceMergePlan:
        """Preview or apply a lossless merge of ``source_workspace_ids`` into ``target_workspace_id``.

        Preserves every task's and session's exact ``cwd`` / ``workspace_path``
        (backfilling the source workspace path when empty) so Git repositories
        and worktrees remain strictly isolated while unifying workspace grouping.
        """
        target, sources = self._resolve_merge_inputs(source_workspace_ids, target_workspace_id)
        if dry_run:
            return self._build_merge_plan(target, sources, dry_run=True, applied=False)

        lock_ids = sorted({target.id, *(s.id for s in sources)})
        async with AsyncExitStack() as stack:
            for wid in lock_ids:
                await stack.enter_async_context(self.workspace_mutation_lock(wid))

            target, sources = self._resolve_merge_inputs(source_workspace_ids, target_workspace_id)
            plan = self._build_merge_plan(target, sources, dry_run=False, applied=True)
            active_working_ids = [
                sid for summary in plan.sources for sid in summary.active_working_sessions
            ]
            if active_working_ids:
                raise ValueError(
                    "Cannot merge workspaces while source sessions are actively working: "
                    + ", ".join(active_working_ids)
                )

            now = self._runtime_now()
            source_by_id = {source.id: source for source in sources}
            source_ids = set(source_by_id)

            # 0. Detach in-process tailers for migrated sessions without deletion-fencing
            # so subsequent reads/sends bind cleanly to the reparented workspace incarnation.
            migrated_session_ids = [
                session_id
                for session_id, session in self.sessions.items()
                if session.workspace_id in source_ids
            ]
            for session_id in migrated_session_ids:
                await stop_session_stream(session_id)

            # 1. Update target workspace member_paths.
            self.workspaces[target.id] = target.model_copy(
                update={
                    "member_paths": list(plan.target_member_paths),
                    "updated_at": now,
                }
            )

            # 2. Reparent tasks, preserving original repo cwd on every record.
            for task_id, task in list(self.tasks.items()):
                if task.workspace_id not in source_ids:
                    continue
                src_ws = source_by_id[task.workspace_id]
                same_root = _same_workspace_root(src_ws.path, target.path)
                preserved_cwd = task.cwd
                preserved_auto_worktree = task.auto_worktree
                if not preserved_cwd and not same_root:
                    if not task.worktree_path:
                        # Preserve src_ws.path even for broad parent sources (e.g. ``~``):
                        # omitting broad paths from target.member_paths prevents over-absorption
                        # while keeping cwd here guarantees start_task fails closed rather than
                        # silently executing inside target.path.
                        preserved_cwd = src_ws.path
                    elif not preserved_auto_worktree:
                        preserved_cwd = task.worktree_path
                if preserved_cwd and preserved_auto_worktree:
                    # start_task and update_task reject auto_worktree=True with an explicit cwd.
                    preserved_auto_worktree = False
                self.tasks[task_id] = task.model_copy(
                    update={
                        "workspace_id": target.id,
                        "cwd": preserved_cwd,
                        "auto_worktree": preserved_auto_worktree,
                        "updated_at": now,
                    }
                )

            # 3. Reparent managed sessions (live & archived), preserving exact workspace_path.
            for session_id, session in list(self.sessions.items()):
                if session.workspace_id not in source_ids:
                    continue
                src_ws = source_by_id[session.workspace_id]
                preserved_ws_path = session.workspace_path or src_ws.path
                self.sessions[session_id] = session.model_copy(
                    update={
                        "workspace_id": target.id,
                        "workspace_path": preserved_ws_path,
                        "updated_at": now,
                    }
                )

            # 4. Reparent reports.
            for report_id, report in list(self.reports.items()):
                if report.workspace_id not in source_ids:
                    continue
                self.reports[report_id] = report.model_copy(update={"workspace_id": target.id})

            # 5. Reparent TaskMailbox events + migrate feedback lessons/evidence + move stream namespaces.
            feedback_store = self._feedback_store()
            for source in sources:
                _migrate_task_mailbox_events(self.task_mailbox, source.id, target.id)
                _migrate_workspace_streams(self._runtime_state_root, source.id, target.id)
                _migrate_feedback_chat_corrections(feedback_store.state_root, source.id, target.id)
                try:
                    target_lessons = list(
                        feedback_store.list_lessons(target.id, include_inactive=True)
                    )
                    existing_target_ids = {lesson.id for lesson in target_lessons}
                    added_lessons = [
                        lesson.model_copy(update={"workspace_id": target.id})
                        for lesson in feedback_store.list_lessons(source.id, include_inactive=True)
                        if lesson.id not in existing_target_ids
                    ]
                    if added_lessons:
                        feedback_store._write_lesson_index(
                            target.id, [*target_lessons, *added_lessons]
                        )
                except Exception:
                    logger.debug(
                        "Skipping feedback lesson migration during merge source=%s target=%s",
                        source.id,
                        target.id,
                        exc_info=True,
                    )
            try:
                _reconcile_target_feedback_scan_cursor(
                    feedback_store.state_root, target.id, source_ids, now
                )
            except Exception:
                logger.debug(
                    "Skipping feedback automation scan_cursor check during merge target=%s",
                    target.id,
                    exc_info=True,
                )

            # 6. Repoint live & archived tabs owned by source workspaces, plus scheduled tasks.
            tabs_changed = False
            for process in ttyd_manager.processes.values():
                if process.workspace_id in source_ids:
                    process.workspace_id = target.id
                    process.workspace_name = target.name
                    tabs_changed = True
            if tabs_changed:
                ttyd_manager._save_state()

            scheduled_changed = False
            for sched_id, sched in list(self.scheduled_tasks.items()):
                if sched.workspace_id not in source_ids:
                    continue
                self.scheduled_tasks[sched_id] = sched.model_copy(
                    update={
                        "workspace_id": target.id,
                        "updated_at": now,
                    }
                )
                scheduled_changed = True

            # 7. Remove merged source workspaces and persist unified state.
            for source_id in source_ids:
                self.workspaces.pop(source_id, None)
            self._save_state()
            if scheduled_changed:
                self._save_scheduled_tasks()

            # 8. Retire now-empty source SQLite document namespaces (streams were already moved).
            for source_id in source_ids:
                try:
                    retire_namespace(self._runtime_state_root / source_id)
                except Exception:
                    logger.debug(
                        "Failed to retire merged source namespace %s", source_id, exc_info=True
                    )

            return plan
