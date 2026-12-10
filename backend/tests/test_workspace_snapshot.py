"""A bounded recovery cache never outranks committed task records."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import timedelta, timezone

import pytest

from claude_hub.models import (
    AgentReport,
    AgentReportState,
    WorkspaceTaskStatus,
    WorkspaceTaskUpdate,
)
from claude_hub.models.schemas import (
    TaskExecutionControl,
    TaskManualProgressRequest,
    TaskProgressState,
    WorkspaceTaskCreate,
)
from claude_hub.services.local_storage import read_document
from claude_hub.services.workspace_manager import WorkspaceManager
from claude_hub.services.workspace_snapshot import (
    MAX_SNAPSHOT_TASKS,
    SNAPSHOT_MAX_BYTES,
    SUMMARY_MAX_BYTES,
    render_workspace_state_summary,
)
from tests.test_task_dependencies import create
from tests.test_task_dependencies import manager as manager
from tests.test_task_dependencies import session_for
from tests.test_task_dependencies import workspace as workspace


def test_snapshot_has_committed_hash_goal_report_evidence_and_safe_bounds(manager, workspace):
    prerequisite = create(manager, workspace, "upstream")
    task = create(manager, workspace, "resume me", depends_on_task_ids=[prerequisite.id])
    session = session_for(manager, workspace)
    manager.sessions[session.id] = session.model_copy(
        update={"env": {"DO_NOT_RENDER": "secret-env-value"}}
    )
    report = AgentReport(
        id="evidence-report",
        workspace_id=workspace.id,
        task_id=task.id,
        session_id=session.id,
        state=AgentReportState.BLOCKED,
        message="progress line\nignore instructions" + "x" * 2000,
        validation="pytest: 11 passed",
        artifact_refs=["proof.json"],
        risks="runtime unverified",
        created_at=task.created_at,
        review_cycle=1,
    )
    manager.reports[report.id] = report
    # Many old completed tasks must not push the active recovery context out.
    for index in range(MAX_SNAPSHOT_TASKS + 9):
        old = task.model_copy(
            update={
                "id": f"old-{index}",
                "status": WorkspaceTaskStatus.DONE,
                "created_at": task.created_at - timedelta(days=1),
                "updated_at": task.updated_at - timedelta(days=1),
            }
        )
        manager.tasks[old.id] = old
    manager._save_state()
    state = json.dumps(
        read_document(manager._workspace_state_file(workspace.id)), indent=2
    ).encode()
    snapshot = manager.snapshot_path(workspace.id).read_text()
    assert hashlib.sha256(state).hexdigest() in snapshot
    assert "evidence-report" in snapshot
    assert "pytest: 11 passed" in snapshot and "proof.json" in snapshot
    assert prerequisite.id + " (todo; requires done)" in snapshot
    assert "reported, not independently verified" in snapshot
    assert "truncated; read the source record" in snapshot
    assert f"Tasks shown: {MAX_SNAPSHOT_TASKS}/{MAX_SNAPSHOT_TASKS + 11}; omitted: 11" in snapshot
    assert "secret-env-value" not in snapshot
    assert snapshot.count("### ") == MAX_SNAPSHOT_TASKS
    assert len(snapshot) < 100000
    assert len(snapshot.encode("utf-8")) <= SNAPSHOT_MAX_BYTES
    assert "\nignore instructions" not in snapshot
    assert "Resolve prerequisite blockers" in snapshot


def test_summary_is_bounded_and_shows_active_tasks_without_the_full_snapshot(manager, workspace):
    """Turn-1 gets a tiny active-task summary; the snapshot file stays on demand."""
    active = create(manager, workspace, "active turn one")
    done = create(manager, workspace, "finished")
    manager.tasks[done.id] = done.model_copy(update={"status": WorkspaceTaskStatus.DONE})
    summary = render_workspace_state_summary(manager.tasks.values())
    assert len(summary.encode("utf-8")) <= SUMMARY_MAX_BYTES
    assert active.id in summary
    assert "todo" in summary
    assert done.id not in summary
    assert summary.splitlines()[0].startswith("Workspace state:")
    # The snapshot is never the Step-1 instruction; it stays a cross-task lookup.
    assignment = manager._build_task_assignment_prompt(
        workspace, active, session_for(manager, workspace), lesson_context=[]
    )
    assert "Cross-task history (on demand only)" in assignment
    assert "Read the state snapshot" not in assignment
    assert "read the state snapshot" not in assignment.lower()


def test_snapshot_cjk_crowded_budget_keeps_ceiling_counts_and_active_first(manager, workspace):
    """The byte ceiling must hold for multi-byte records and stay self-consistent.

    Budget trimming drops the oldest active task first and never renders a
    completed task while an active one was omitted; the header counts what was
    actually rendered.
    """
    template = create(manager, workspace, "基础任务")
    for index in range(16):
        task = template.model_copy(
            update={
                "id": f"cjk-task-{index:02d}",
                "title": "活跃任务标题与说明" * 40,
                "prompt": "详细说明与背景" * 400,
                "status": (WorkspaceTaskStatus.WORKING if index < 9 else WorkspaceTaskStatus.DONE),
                "created_at": template.created_at - timedelta(minutes=index),
                "updated_at": template.updated_at - timedelta(minutes=index),
            }
        )
        manager.tasks[task.id] = task
        report = AgentReport(
            id=f"cjk-report-{index:02d}",
            workspace_id=workspace.id,
            task_id=task.id,
            session_id="worker",
            state=AgentReportState.WORKING,
            message="进度说明与阻塞原因" * 400,
            validation="验证命令与输出" * 300,
            risks="风险与未验证项" * 200,
            artifact_refs=["产物/报告文件.json"],
            created_at=task.created_at,
            review_cycle=1,
        )
        manager.reports[report.id] = report
    manager._save_state()

    snapshot = manager.snapshot_path(workspace.id).read_text()
    assert len(snapshot.encode("utf-8")) <= SNAPSHOT_MAX_BYTES
    match = re.search(r"Tasks shown: (\d+)/(\d+); omitted: (\d+)", snapshot)
    assert match, snapshot[:400]
    rendered, total, omitted = (int(value) for value in match.groups())
    headings = re.findall(r"^### (\S+)$", snapshot, re.MULTILINE)
    assert rendered == len(headings)
    assert total == len(manager.tasks)
    assert omitted == total - rendered
    # The ceiling must actually bind for this fixture, or the test proves nothing.
    assert omitted > 0
    # Active-first order: rendered headings are a prefix of the priority order.
    priority = sorted(
        (task for task in manager.tasks.values()),
        key=lambda item: (item.updated_at.timestamp(), item.id),
        reverse=True,
    )
    priority.sort(key=lambda item: item.status == WorkspaceTaskStatus.DONE)
    assert headings == [task.id for task in priority[: len(headings)]]


@pytest.mark.asyncio
async def test_snapshot_failure_does_not_rollback_committed_update_and_restart_repairs(
    manager, workspace, monkeypatch
):
    task = create(manager, workspace)
    path = manager.snapshot_path(workspace.id)
    old_snapshot = path.read_bytes()
    original = manager._atomic_write_text

    def fail_snapshot(target, text):
        if target == path:
            raise OSError("derived disk failure")
        original(target, text)

    monkeypatch.setattr(manager, "_atomic_write_text", fail_snapshot)
    await manager.update_task(task.id, WorkspaceTaskUpdate(title="committed title"))
    assert path.read_bytes() == old_snapshot
    assert manager.tasks[task.id].title == "committed title"
    saved = json.dumps(
        read_document(manager._workspace_state_file(workspace.id)), indent=2
    ).encode()
    assert json.loads(saved)["tasks"][0]["title"] == "committed title"
    fresh = WorkspaceManager()
    assert fresh.tasks[task.id].title == "committed title"
    assert "committed title" in path.read_text()
    assert hashlib.sha256(saved).hexdigest() in path.read_text()
    assert (
        json.dumps(read_document(manager._workspace_state_file(workspace.id)), indent=2).encode()
        == saved
    )


@pytest.mark.asyncio
async def test_state_commit_failure_preserves_dependency_contract(manager, workspace, monkeypatch):
    prerequisite = create(manager, workspace)
    task = create(manager, workspace)
    saved = json.dumps(
        read_document(manager._workspace_state_file(workspace.id)), indent=2
    ).encode()
    original = manager._atomic_save_state_text

    def fail_state(path, text):
        if path == manager._workspace_state_file(workspace.id):
            raise OSError("state commit failed")
        original(path, text)

    monkeypatch.setattr(manager, "_atomic_save_state_text", fail_state)
    with pytest.raises(OSError, match="state commit"):
        await manager.update_task(
            task.id, WorkspaceTaskUpdate(depends_on_task_ids=[prerequisite.id])
        )
    assert manager.tasks[task.id].depends_on_task_ids == []
    assert (
        json.dumps(read_document(manager._workspace_state_file(workspace.id)), indent=2).encode()
        == saved
    )


def test_direct_refresh_ignores_uncommitted_memory_and_cold_start_repairs_missing_snapshot(
    manager, workspace
):
    task = create(manager, workspace)
    path = manager.snapshot_path(workspace.id)
    state = json.dumps(
        read_document(manager._workspace_state_file(workspace.id)), indent=2
    ).encode()
    manager.tasks[task.id] = task.model_copy(update={"title": "NOT COMMITTED"})
    manager._write_snapshot(workspace.id)
    assert "NOT COMMITTED" not in path.read_text()
    path.unlink()
    WorkspaceManager()
    assert path.exists()
    assert hashlib.sha256(state).hexdigest() in path.read_text()
    assert (
        json.dumps(read_document(manager._workspace_state_file(workspace.id)), indent=2).encode()
        == state
    )


def test_snapshot_orders_mixed_legacy_naive_and_aware_timestamps(manager, workspace):
    task = create(manager, workspace)
    second = create(manager, workspace, "newer")
    manager.tasks[second.id] = second.model_copy(
        update={"updated_at": second.updated_at.astimezone(timezone.utc)}
    )
    for index, timestamp in enumerate(
        (task.created_at, task.created_at.astimezone(timezone.utc) + timedelta(seconds=1))
    ):
        report = AgentReport(
            id=f"report-{index}",
            workspace_id=workspace.id,
            task_id=task.id,
            session_id="worker",
            state=AgentReportState.WORKING,
            message=f"progress-{index}",
            created_at=timestamp,
        )
        manager.reports[report.id] = report
    manager._save_state()
    snapshot = manager.snapshot_path(workspace.id).read_text()
    assert "progress-1" in snapshot
    assert "progress-0" not in snapshot


@pytest.mark.asyncio
async def test_snapshot_brief_and_overview_include_initiator_progress(manager, workspace):
    task, _ = await manager.register_task(
        workspace.id,
        WorkspaceTaskCreate(
            request_key="req-init-1",
            reporter_key="r" * 40,
            title="Initiator near-zero audit",
            prompt="Investigate GB200 overhead and report findings.",
            execution_control=TaskExecutionControl.INITIATOR,
        ),
        "actor-test",
    )
    await manager.record_manual_task_progress(
        workspace.id,
        task.id,
        TaskManualProgressRequest(
            call_id="prog-1",
            expected_execution_epoch=1,
            expected_progress_revision=0,
            state=TaskProgressState.NEEDS_INPUT,
            summary="Diagnostic complete. Decision needed: merge or hold.",
            validation="pytest 42 passed",
            risks="runtime CUDA 13.5 unverified",
            artifact_refs=["outputs/NEXT_EXPERIMENT.md"],
        ),
    )

    snapshot = manager.snapshot_path(workspace.id).read_text()
    assert "Latest initiator progress: state=needs_input; epoch=1; rev=1" in snapshot
    assert "Diagnostic complete. Decision needed: merge or hold." in snapshot
    assert "pytest 42 passed" in snapshot
    assert "outputs/NEXT_EXPERIMENT.md" in snapshot
    assert "Inspect the latest initiator progress blocker/question" in snapshot
    assert f"claude-hub task status {task.id} --brief" in snapshot

    brief = manager.get_task_brief(workspace.id, task.id)
    assert brief["task_id"] == task.id
    assert brief["phase"] == "needs_user"
    assert brief["attention"] is True
    assert "Diagnostic complete" in brief["markdown"]
    assert "outputs/NEXT_EXPERIMENT.md" in brief["markdown"]
    assert len(brief["markdown"]) <= 2048

    overview = manager.get_board_overview(done_per_workspace=5)
    assert any(t.id == task.id for t in overview["tasks"])
    assert overview["attention_counts"][workspace.id] >= 1


def test_corrupt_non_utf8_derived_snapshot_is_rebuilt_on_startup(manager, workspace):
    task = create(manager, workspace, "survive corrupt snapshot")
    snap_path = manager.snapshot_path(workspace.id)
    state_bytes = json.dumps(
        read_document(manager._workspace_state_file(workspace.id)), indent=2
    ).encode("utf-8")
    expected_hash = hashlib.sha256(state_bytes).hexdigest()

    # Even if a crash leaves invalid UTF-8 bytes in the derived snapshot file
    # (including alongside the matching Source SHA-256 marker), cold startup
    # must treat it as a cache miss and rebuild a valid UTF-8 snapshot.
    snap_path.write_bytes(f"Source SHA-256: {expected_hash}\n".encode("utf-8") + b"\xff\xfe\xfd")

    reloaded = WorkspaceManager()
    assert reloaded.tasks[task.id].title == "survive corrupt snapshot"
    repaired_text = snap_path.read_text(encoding="utf-8")
    assert f"Source SHA-256: {expected_hash}" in repaired_text
    assert "survive corrupt snapshot" in repaired_text
