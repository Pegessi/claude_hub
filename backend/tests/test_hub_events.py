"""Comprehensive unit and integration tests for HubEventStream, Pillar A memory engine,
subtractive cleanup, zero-shadow-table obligation patrol, and bidirectional handoff."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from claude_hub.api import task_notifications
from claude_hub.cli.main import cli
from claude_hub.models import (
    AgentReport,
    AgentReportCreate,
    AgentReportState,
    AgentType,
    ManagedSession,
    ManagedSessionStatus,
    SessionKind,
    TaskPhase,
    Workspace,
    WorkspaceCreate,
    WorkspaceSessionRole,
    WorkspaceTask,
    WorkspaceTaskCreate,
    WorkspaceTaskRecipe,
    WorkspaceTaskStatus,
)
from claude_hub.services import workspace_manager
from claude_hub.services.dot import Card, DotService, DotStore
from claude_hub.services.dot.context import (
    build_session_pack,
    build_turn_pack,
    recall_worker_preferences,
)
from claude_hub.services.dot.index import DotIndex, is_episodic_card, query_terms
from claude_hub.services.dot.prompts import (
    MORNING_PATROL_CRON,
    MORNING_PATROL_MESSAGE,
    TIDY_MESSAGE,
    WAKE_MESSAGE,
)
from claude_hub.services.dot.runtime.session import _classify_dot_system_turn
from claude_hub.services.dot.runtime.work import (
    _build_delegate_receipt,
    collect_pending_obligations,
)
from claude_hub.services.hub_events import (
    EVENTS_PER_HOUR,
    HubEventRateLimitError,
    HubEventStream,
    compute_deliver_after,
)
from claude_hub.services.task_brief import build_task_brief_payload
from claude_hub.services.task_lifecycle import LifecycleFacts, TaskNotice, derive_task_lifecycle

# ── Pillar B.1: HubEventStream & Quiet-Window / Rate Limiting ──────────


def test_hub_event_stream_publish_dedupe_and_cursor(tmp_path: Path) -> None:
    stream = HubEventStream(tmp_path / "hub_events.json")
    assert stream.get_cursor("dot") == 0

    rec1, created1 = stream.publish(
        dedupe_key="evt-1",
        topic="task.done",
        source="hub",
        kind="task_done",
        title="Task 1 finished",
        summary="All checks passed",
        severity="normal",
        now_epoch=1000.0,
    )
    assert created1 is True
    assert rec1.seq == 1
    assert rec1.read is False

    # Idempotent duplicate publish
    rec1_dup, created_dup = stream.publish(
        dedupe_key="evt-1",
        topic="task.done",
        source="hub",
        kind="task_done",
        title="Task 1 finished",
        summary="All checks passed",
        severity="normal",
        now_epoch=1005.0,
    )
    assert created_dup is False
    assert rec1_dup.seq == rec1.seq

    rec2, created2 = stream.publish(
        dedupe_key="evt-2",
        topic="task.failed",
        source="hub",
        kind="task_failed",
        title="Task 2 failed",
        summary="Exit code 1",
        severity="urgent",
        now_epoch=1010.0,
    )
    assert created2 is True
    assert rec2.seq == 2

    unread = stream.list_events(subscriber="dot", unread_only=True)
    assert [r.seq for r in unread] == [1, 2]

    # Advance cursor to seq 1: only seq 2 remains unread
    assert stream.advance_cursor(1, subscriber="dot") == 1
    assert stream.get_cursor("dot") == 1
    assert [r.seq for r in stream.list_events(subscriber="dot", unread_only=True)] == [2]

    # Reopen seq 1 via mark_unread -> cursor rolls back to 0
    assert stream.mark_unread([rec1.id], subscriber="dot") == 1
    assert stream.get_cursor("dot") == 0
    assert [r.seq for r in stream.list_events(subscriber="dot", unread_only=True)] == [1, 2]

    # Mark all read advances cursor to max seq (2)
    assert stream.mark_read(None, subscriber="dot") == 2
    assert stream.get_cursor("dot") == 2
    assert stream.list_events(subscriber="dot", unread_only=True) == []


def test_quiet_window_deferral_and_urgent_bypass(tmp_path: Path) -> None:
    stream = HubEventStream(tmp_path / "hub_events.json")
    late_night = datetime(2026, 11, 28, 23, 45, 0).astimezone()
    early_morning = datetime(2026, 11, 29, 2, 15, 0).astimezone()
    daytime = datetime(2026, 11, 29, 14, 0, 0).astimezone()

    # Non-urgent late night (23:45) defers to next day 09:00
    deferred_late = compute_deliver_after(
        severity="normal",
        kind="task_review_passed",
        now_epoch=late_night.timestamp(),
        local_now=late_night,
        defer_quiet_window=True,
    )
    expected_9am = datetime(2026, 11, 29, 9, 0, 0, tzinfo=late_night.tzinfo).timestamp()
    assert deferred_late == expected_9am

    # Non-urgent early morning (02:15) defers to same day 09:00
    deferred_early = compute_deliver_after(
        severity="digest",
        kind="morning_patrol",
        now_epoch=early_morning.timestamp(),
        local_now=early_morning,
        defer_quiet_window=True,
    )
    assert deferred_early == expected_9am

    # Urgent event during quiet window delivers immediately
    urgent_ts = compute_deliver_after(
        severity="urgent",
        kind="task_failed",
        now_epoch=late_night.timestamp(),
        local_now=late_night,
        defer_quiet_window=True,
    )
    assert urgent_ts == late_night.timestamp()

    # Daytime non-urgent delivers immediately
    day_ts = compute_deliver_after(
        severity="normal",
        kind="task_review_passed",
        now_epoch=daytime.timestamp(),
        local_now=daytime,
        defer_quiet_window=True,
    )
    assert day_ts == daytime.timestamp()

    # Due filtering in list_events
    stream.publish(
        dedupe_key="deferred-1",
        topic="task.done",
        source="hub",
        kind="task_review_passed",
        title="Deferred review",
        severity="normal",
        deliver_after=expected_9am,
        now_epoch=late_night.timestamp(),
    )
    assert stream.list_events(due_only=True, now_epoch=late_night.timestamp()) == []
    assert len(stream.list_events(due_only=True, now_epoch=expected_9am + 1)) == 1


def test_rate_limit_and_suppressed_zero_quota(tmp_path: Path) -> None:
    stream = HubEventStream(tmp_path / "hub_events.json")
    now = 50_000.0
    # Suppressed receipts consume 0 quota
    for idx in range(25):
        assert stream.record_suppressed(source="feishu", dedupe_key=f"sup-{idx}") is True
        assert stream.has_receipt(f"sup-{idx}") is True

    # Can still publish full 60 events/hour for source="feishu"
    for idx in range(EVENTS_PER_HOUR):
        _, created = stream.publish(
            dedupe_key=f"real-{idx}",
            topic="feishu.mention",
            source="feishu",
            kind="external_event",
            title=f"Msg {idx}",
            trust_level="external_untrusted",
            now_epoch=now + idx,
            enforce_rate_limit=True,
        )
        assert created is True

    with pytest.raises(HubEventRateLimitError) as exc_info:
        stream.publish(
            dedupe_key="real-overflow",
            topic="feishu.mention",
            source="feishu",
            kind="external_event",
            title="Overflow",
            trust_level="external_untrusted",
            now_epoch=now + 60,
            enforce_rate_limit=True,
        )
    assert exc_info.value.retry_after >= 3500


# ── Pillar A: Card Scope, Supersedes, Worker Preferences & Episodic Isolation ──


def test_card_supersedes_similar_cards_and_episodic_isolation(tmp_path: Path) -> None:
    store = DotStore(tmp_path / "dot")
    store.ensure()
    index = DotIndex(store)

    old_card = store.save_card(
        Card(
            id="",
            kind="user",
            title="Coding style preference",
            summary="Prefer functional helpers in Python",
            body="Use small pure functions and explicit types.",
            scope="always",
            shared_with_workers=True,
        )
    )
    new_card = store.save_card(
        Card(
            id="",
            kind="user",
            title="Coding style preference v2",
            summary="Prefer functional helpers and strict mypy in Python",
            body="Use pure functions, strict mypy, and zero global state.",
            scope="always",
            shared_with_workers=True,
        )
    )
    similar = index.find_similar_cards(new_card)
    assert any(item["id"] == old_card.id for item in similar)

    superseded = store.supersede_card(old_card.id, new_card.id)
    assert superseded is not None
    assert superseded.archived is True
    assert superseded.superseded_by == new_card.id

    # Episodic result card (`w-result-*` / `source="task:..."`) is excluded from default recall
    ep_card = store.save_card(
        Card(
            id="w-result-task-99",
            kind="work",
            title="Result: Fix mypy in Python helpers",
            summary="[done] Fixed mypy in Python helpers",
            body="Changed helpers.py",
            source="task:task-99",
            scope="workspace:ws-1",
        )
    )
    assert is_episodic_card(ep_card) is True
    default_hits = index.search("Python helpers mypy")
    assert all(hit.id != ep_card.id for hit in default_hits)
    assert any(hit.id == new_card.id for hit in default_hits)

    # Explicit include_episodic=True finds it
    all_hits = index.search("Python helpers mypy", include_episodic=True)
    assert any(hit.id == ep_card.id for hit in all_hits)


def test_recall_worker_preferences_and_turn_pack_inline_snippets(tmp_path: Path) -> None:
    store = DotStore(tmp_path / "dot")
    store.ensure()
    index = DotIndex(store)

    # 1. Dot-only always card -> in Dot session_pack, NOT in worker preferences
    store.save_card(
        Card(
            id="u-dot-only",
            kind="user",
            title="Reply tone",
            summary="Always answer concisely in Chinese",
            body="Lead with conclusion in Chinese.",
            scope="always",
            shared_with_workers=False,
        )
    )
    # 2. Worker-shared always card -> in worker preferences when writable=True, NOT in Dot session_pack
    store.save_card(
        Card(
            id="u-worker-always",
            kind="user",
            title="Git commit convention",
            summary="Use conventional commits",
            body="Always format commits as feat:/fix: and run verify.sh check-staged.",
            scope="always",
            shared_with_workers=True,
        )
    )
    # 3. Workspace-scoped shared card -> recalled in matching workspace
    store.save_card(
        Card(
            id="k-ws-pref",
            kind="knowledge",
            title="Database migration rule",
            summary="Use WAL mode on storage.sqlite3",
            body="All tables must use local_storage.connection on storage.sqlite3 with WAL mode.",
            scope="workspace:ws-alpha",
            shared_with_workers=True,
        )
    )
    # 4. Other workspace card -> never recalled for ws-alpha
    store.save_card(
        Card(
            id="k-other-ws",
            kind="knowledge",
            title="Other workspace migration rule",
            summary="Use Postgres in ws-beta",
            body="Postgres migration rule for ws-beta.",
            scope="workspace:ws-beta",
            shared_with_workers=True,
        )
    )

    session_pack = build_session_pack(store)
    assert "u-dot-only" in session_pack
    assert "u-worker-always" not in session_pack

    # Writable worker in ws-alpha gets both u-worker-always and k-ws-pref
    worker_prefs = recall_worker_preferences(
        "ws-alpha",
        "AlphaRepo",
        "Add database migration table in storage.sqlite3",
        writable=True,
        store=store,
    )
    assert "u-worker-always" in worker_prefs
    assert "k-ws-pref" in worker_prefs
    assert "WAL mode" in worker_prefs
    assert "k-other-ws" not in worker_prefs

    # Read-only reviewer/triage worker ALSO receives `always` + `shared_with_workers` engineering guardrails
    readonly_prefs = recall_worker_preferences(
        "ws-alpha",
        "AlphaRepo",
        "Review database migration table in storage.sqlite3",
        writable=False,
        store=store,
    )
    assert "u-worker-always" in readonly_prefs
    assert "k-ws-pref" in readonly_prefs

    # Turn pack uses active Focus steps in query and renders inline body snippet
    store.add_focus(
        "Upgrade storage layer",
        priority=1,
        steps=[
            {"label": "Design schema", "status": "done"},
            {"label": "Database migration rule WAL", "status": "active"},
        ],
        waiting_on="agent",
    )
    store.upsert_work("t-1", workspace_id="ws-alpha", title="Migrate DB", status="working")
    turn_pack = build_turn_pack(
        store,
        index,
        "How is the current step going?",
        first_turn=False,
        session_turn=2,
        wake=False,
    )
    assert "✓ Design schema; ▶ Database migration rule WAL" in turn_pack.text
    assert "(waiting on agent)" in turn_pack.text
    assert "k-ws-pref" in turn_pack.text
    assert "local_storage.connection on storage.sqlite3" in turn_pack.text


# ── Pillar B.2 & B.3: Auto-Accept Readonly, Obligation Scan, Structured Wake, Handoff ──


@pytest.mark.asyncio
async def test_readonly_task_auto_accepted_on_completion_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = DotStore(tmp_path / "dot")
    store.ensure()
    store.update_state(tab_id="dot-tab")
    dot = DotService(store)
    monkeypatch.setattr("claude_hub.services.dot.get_dot_service", lambda: dot)

    now = datetime.now()
    ro_task = WorkspaceTask(
        id="task-ro-1",
        workspace_id="ws-1",
        title="Diagnose memory spike",
        prompt="Read-only triage",
        agent_type=AgentType.CODEX,
        status=WorkspaceTaskStatus.REVIEW,
        recipe=WorkspaceTaskRecipe.TRIAGE_DIAGNOSE,
        human_acceptance_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    monkeypatch.setattr(workspace_manager, "tasks", {ro_task.id: ro_task})
    accepted_calls: list[tuple[str, str]] = []

    def fake_accept(task_id: str, *, summary: str = "", accepted_by: str = "") -> None:
        accepted_calls.append((task_id, accepted_by))
        workspace_manager.tasks[task_id] = workspace_manager.tasks[task_id].model_copy(
            update={"status": WorkspaceTaskStatus.DONE, "human_accepted_at": now}
        )

    monkeypatch.setattr(
        "claude_hub.services.workspace_manager.accept_task", fake_accept, raising=False
    )
    dot.store.upsert_work(
        ro_task.id,
        workspace_id="ws-1",
        title=ro_task.title,
        status="review",
    )

    notice = TaskNotice(
        kind="attention",
        title=ro_task.title,
        text="Finished diagnosis; root cause is cache retention.",
        tone="done",
        phase="awaiting_acceptance",
        reason="awaiting_acceptance",
    )
    outcome = await task_notifications.deliver_task_notice(ro_task, notice)
    assert outcome == "sent"
    # Event was recorded for Dot to relay
    inbox = dot.store.list_inbox()
    assert len(inbox) == 1
    assert inbox[0]["kind"] == "task_review_passed"
    # And the read-only task was automatically accepted & closed in work.json
    assert accepted_calls == [("task-ro-1", "hub_readonly_auto_accept")]
    assert workspace_manager.tasks[ro_task.id].status == WorkspaceTaskStatus.DONE
    work_item = dot.store.get_work(ro_task.id)
    assert work_item is not None and work_item["closed"] is True


@pytest.mark.asyncio
async def test_zero_shadow_table_obligation_scan_and_morning_patrol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = DotStore(tmp_path / "dot")
    store.ensure()
    store.update_state(tab_id="dot-tab")
    dot = DotService(store)

    now = datetime.now()
    t_accept = WorkspaceTask(
        id="t-accept",
        workspace_id="ws-1",
        title="Writable feature ready",
        prompt="Feature",
        agent_type=AgentType.CODEX,
        status=WorkspaceTaskStatus.REVIEW,
        recipe=WorkspaceTaskRecipe.STANDARD,
        human_acceptance_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    t_readonly = WorkspaceTask(
        id="t-ro",
        workspace_id="ws-1",
        title="Readonly triage",
        prompt="Triage",
        agent_type=AgentType.CODEX,
        status=WorkspaceTaskStatus.REVIEW,
        recipe=WorkspaceTaskRecipe.TRIAGE_DIAGNOSE,
        human_acceptance_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    t_failed = WorkspaceTask(
        id="t-failed",
        workspace_id="ws-1",
        title="Broken build",
        prompt="Build",
        agent_type=AgentType.CODEX,
        status=WorkspaceTaskStatus.FAILED,
        failed_at=now,
        created_at=now,
        updated_at=now,
    )
    fake_tasks = {t.id: t for t in (t_accept, t_readonly, t_failed)}
    monkeypatch.setattr(workspace_manager, "tasks", fake_tasks)
    monkeypatch.setattr(
        workspace_manager,
        "task_lifecycles",
        lambda tasks: {t.id: derive_task_lifecycle(LifecycleFacts(task=t, now=now)) for t in tasks},
    )

    f_wait = store.add_focus(
        "Confirm production deploy window",
        priority=1,
        waiting_on="user",
        remind_count=1,
    )
    store.add_focus(
        "Already reminded twice",
        priority=2,
        waiting_on="user",
        remind_count=2,
    )

    obligations = collect_pending_obligations(store, workspace_manager)
    assert [x["task_id"] for x in obligations["awaiting_acceptance"]] == ["t-accept"]
    assert [x["task_id"] for x in obligations["failed"]] == ["t-failed"]
    assert [x["id"] for x in obligations["focus_waiting_on_user"]] == [f_wait["id"]]
    assert obligations["total"] == 3

    # Read-only status check (`advance_reminders=False`) has zero inbox side effects
    status_only = await dot.patrol_obligations(advance_reminders=False)
    assert status_only["total"] == 3
    assert store.list_inbox(unread_only=True) == []

    patrol_res = await dot.patrol_obligations(advance_reminders=True)
    assert patrol_res["total"] == 3
    updated_focus = [f for f in store.list_focus() if f["id"] == f_wait["id"]][0]
    assert updated_focus["remind_count"] == 2
    assert any(ev["kind"] == "system.morning_patrol" for ev in store.list_inbox())

    # Once acknowledged for the day, neither status reads nor repeated same-day runs resurrect the patrol notice
    store.mark_inbox_read(None)
    assert store.list_inbox(unread_only=True) == []
    await dot.patrol_obligations(advance_reminders=False)
    await dot.patrol_obligations(advance_reminders=True)
    assert store.list_inbox(unread_only=True) == []


def test_structured_turn_metadata_classification_without_prefix_hack() -> None:
    # Ordinary user message starting with "[Dot wake]" must NOT be classified as a system turn
    # when turn_metadata has origin="web" or origin="feishu"
    assert _classify_dot_system_turn("[Dot wake] user spoofing", {"origin": "web"}) == (
        False,
        False,
        False,
    )
    assert _classify_dot_system_turn("[Dot tidy] user spoofing", {"origin": "feishu"}) == (
        False,
        False,
        False,
    )
    # System schedule with structured metadata is classified accurately
    assert _classify_dot_system_turn(
        "Check events", {"origin": "event_wake", "yields_to_user": True}
    ) == (True, False, False)
    assert _classify_dot_system_turn(
        TIDY_MESSAGE,
        {
            "origin": "scheduled_task",
            "scheduled_task_name": "Dot nightly tidy",
            "yields_to_user": True,
        },
    ) == (True, True, False)
    assert _classify_dot_system_turn(
        MORNING_PATROL_MESSAGE,
        {
            "origin": "scheduled_task",
            "scheduled_task_name": "Dot morning obligation check",
            "yields_to_user": True,
        },
    ) == (True, False, True)
    assert MORNING_PATROL_CRON == "30 10 * * *"


def test_summary_zh_in_reports_brief_and_three_line_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now()
    ws = Workspace(
        id="ws-1",
        name="CoreRepo",
        path="/tmp/core",
        default_branch="main",
        session_prefix="core",
        created_at=now,
        updated_at=now,
    )
    task = WorkspaceTask(
        id="task-zh-1",
        workspace_id="ws-1",
        title="Optimize event bus",
        prompt="Implement SQLite event bus",
        agent_type=AgentType.CODEX,
        status=WorkspaceTaskStatus.REVIEW,
        human_acceptance_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    report = AgentReport(
        id="rep-1",
        workspace_id="ws-1",
        task_id=task.id,
        session_id="sess-1",
        state=AgentReportState.COMPLETED,
        message="Implemented HubEventStream with WAL storage.",
        summary_zh="已完成 HubEventStream 统一事件流与 WAL 持久化。",
        validation="pytest tests/test_hub_events.py passed",
        changed_files=["backend/claude_hub/services/hub_events.py"],
        created_at=now,
    )
    lifecycle = derive_task_lifecycle(LifecycleFacts(task=task, now=now))
    brief = build_task_brief_payload(
        workspace=ws,
        task=task,
        lifecycle=lifecycle,
        reports=[report],
        events=[],
        blockers=[],
    )
    assert brief["summary_zh"] == "已完成 HubEventStream 统一事件流与 WAL 持久化。"
    assert "已完成 HubEventStream 统一事件流与 WAL 持久化。" in brief["latest_outcome"]
    assert "已完成 HubEventStream 统一事件流与 WAL 持久化。" in brief["markdown"]

    # 3-line receipt format check
    receipt = _build_delegate_receipt(
        goal="Unify event stream",
        checks=["pytest passes"],
        agent_type="codex",
        auto_worktree=True,
        readonly=False,
        why="Codex excels at SQLite refactoring",
    )
    lines = receipt.splitlines()
    assert len(lines) == 3
    assert "chat+ephemeral" not in receipt

    # CLI `task continue` returns 3-line receipt_summary
    runner = CliRunner()

    class _FakeClient:
        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def continue_task(self, task_id: str, body: dict[str, Any]) -> dict[str, Any]:
            return {
                "id": task_id,
                "title": "Optimize event bus",
                "agent_type": "codex",
                "session_id": "sess-1",
                "status": "working",
            }

        def create_report(self, session_id: str, body: dict[str, Any]) -> dict[str, Any]:
            return {"id": "rep-cli", "session_id": session_id, **body}

    monkeypatch.setattr("claude_hub.cli.main.get_client", lambda _ctx: _FakeClient())
    res_cont = runner.invoke(
        cli, ["--json", "task", "continue", "task-zh-1", "--message", "Address review note"]
    )
    assert res_cont.exit_code == 0, res_cont.output
    import json

    cont_payload = json.loads(res_cont.output)
    assert "receipt_summary" in cont_payload
    assert len(cont_payload["receipt_summary"].splitlines()) == 3

    res_rep = runner.invoke(
        cli,
        [
            "--json",
            "session",
            "report",
            "sess-1",
            "--state",
            "completed",
            "--message",
            "Done in English",
            "--summary-zh",
            "中文三行摘要",
        ],
    )
    assert res_rep.exit_code == 0, res_rep.output
    rep_payload = json.loads(res_rep.output)
    assert rep_payload["summary_zh"] == "中文三行摘要"


def test_legacy_inbox_and_events_db_migration_is_idempotent(tmp_path: Path) -> None:
    """Finding #3: Legacy dot/inbox.json and dot/index.sqlite.events migrate cleanly into storage.sqlite3."""
    import json
    import sqlite3

    from claude_hub.services.feishu_realtime_agent import RealtimeDecision
    from claude_hub.services.feishu_realtime_delivery import _read_delivery

    dot_home = tmp_path / "dot"
    dot_home.mkdir(parents=True)
    # 1. Seed legacy inbox.json with one unread and one read item
    (dot_home / "inbox.json").write_text(
        json.dumps(
            [
                {
                    "id": "leg-1",
                    "at": "2026-11-28T10:00:00+00:00",
                    "kind": "task_ready",
                    "text": "Legacy task — finished",
                    "task_id": "t-legacy",
                    "key": "task_ready:t-legacy",
                    "read": False,
                },
                {
                    "id": "leg-2",
                    "at": "2026-11-28T09:00:00+00:00",
                    "kind": "task_done",
                    "text": "Older task — done",
                    "key": "task_done:t-old",
                    "read": True,
                },
            ]
        ),
        encoding="utf-8",
    )
    # 2. Seed legacy index.sqlite.events with ingress receipts and realtime_triage state
    legacy_db_path = dot_home / "index.sqlite.events"
    with sqlite3.connect(legacy_db_path) as db:
        db.execute(
            "CREATE TABLE ingress (key TEXT PRIMARY KEY, source TEXT NOT NULL, accepted_at REAL NOT NULL)"
        )
        db.execute(
            "INSERT INTO ingress VALUES (?, ?, ?)",
            ("external:suppressed-hash", "feishu", 0.0),
        )
        db.execute(
            "INSERT INTO ingress VALUES (?, ?, ?)",
            ("external:accepted-hash", "ci", 1700000000.0),
        )
        db.execute(
            "CREATE TABLE realtime_triage (key TEXT PRIMARY KEY, decision TEXT NOT NULL, notified INTEGER NOT NULL DEFAULT 0, followup_due INTEGER NOT NULL DEFAULT 0)"
        )
        dec = RealtimeDecision(decision="investigate", summary="Legacy triage summary")
        db.execute(
            "INSERT INTO realtime_triage VALUES (?, ?, 1, 1)",
            ("msg-legacy-1", dec.model_dump_json()),
        )
        db.commit()

    store = DotStore(dot_home)
    unread = store.list_inbox(unread_only=True)
    assert [item["id"] for item in unread] == ["leg-1"]
    assert unread[0]["task_id"] == "t-legacy"

    all_items = store.list_inbox(unread_only=False)
    keys = {item.get("key") for item in all_items}
    assert "task_ready:t-legacy" in keys
    assert "task_done:t-old" in keys
    assert "external:accepted-hash" in keys
    # Suppressed receipt is remembered for dedupe without appearing in inbox
    assert store.events.has_receipt("external:suppressed-hash")
    assert "external:suppressed-hash" not in keys

    # Realtime triage delivery state migrated cleanly
    triage_state = _read_delivery(store, "msg-legacy-1")
    assert triage_state.notified is True
    assert triage_state.followup_due is True
    assert triage_state.decision is not None
    assert triage_state.decision.summary == "Legacy triage summary"

    # Re-opening / re-running migration is 100% idempotent
    store2 = DotStore(dot_home)
    assert [item["id"] for item in store2.list_inbox(unread_only=True)] == ["leg-1"]


def test_partial_turn_pack_ack_keeps_unshown_events_unread_and_crash_recovers(
    tmp_path: Path,
) -> None:
    """Findings #1 & #2: >12 events cut from turn pack stay unread after _turn_ended, and startup recovers crashed deliveries."""
    store = DotStore(tmp_path / "dot")
    service = DotService(store)
    store.update_state(tab_id="tab-dot")

    created = [
        store.add_inbox("task_ready", f"item {idx:02d} — ready", key=f"k-{idx:02d}")
        for idx in range(15)
    ]
    plan = service.prepare_turn(WAKE_MESSAGE, None)
    # Only the newest 12 fit; oldest 3 (00, 01, 02) were not shown in this turn!
    assert len(plan.delivered_event_ids) == 12
    assert created[0]["id"] not in plan.delivered_event_ids
    assert created[14]["id"] in plan.delivered_event_ids

    service.mark_delivered(plan.delivery_id)
    # Simulate uninterrupted turn completion -> must NOT advance ack_seq past unshown 00..02!
    service._turn_ended(None, None, service._utc_now().isoformat(), failed=False, cancelled=False)
    remaining = store.list_inbox(unread_only=True)
    assert [item["id"] for item in remaining] == [
        created[0]["id"],
        created[1]["id"],
        created[2]["id"],
    ]

    # Now prepare & reserve in-flight the remaining 3, then simulate a process crash/restart before _turn_ended!
    plan2 = service.prepare_turn(WAKE_MESSAGE, None)
    assert len(plan2.delivered_event_ids) == 3
    service.mark_delivered(plan2.delivery_id)
    assert service.visible_inbox(unread_only=True) == []
    assert (
        len(store.list_inbox(unread_only=True)) == 3
    ), "SQLite ack_seq/read does NOT advance on mark_delivered!"
    assert store.events.get_cursor() == 0

    restarted_service = DotService(store)
    restored = restarted_service.recover_interrupted_deliveries()
    assert restored == 3
    assert [item["id"] for item in restarted_service.visible_inbox(unread_only=True)] == [
        created[0]["id"],
        created[1]["id"],
        created[2]["id"],
    ]
    assert [item["id"] for item in store.list_inbox(unread_only=True)] == [
        created[0]["id"],
        created[1]["id"],
        created[2]["id"],
    ]

    # Verify structured wake metadata + mid-yield crash safety:
    # 1) Scheduler emits event_wake + target_seq metadata for Dot wake schedule
    from types import SimpleNamespace

    from claude_hub.services import workspace_manager
    from claude_hub.services.dot import reset_dot_service

    store.update_state(wake_schedule_id="sched-wake-meta")
    reset_dot_service(restarted_service)
    try:
        run_obj = SimpleNamespace(id="run-w1", scheduled_task_id="sched-wake-meta")
        task_obj = SimpleNamespace(id="sched-wake-meta", name="Dot wake-up")
        meta = workspace_manager._scheduled_intent_metadata(run_obj, task_obj)  # type: ignore[arg-type]
        assert meta["event_wake"] is True
        assert meta["system_turn_kind"] == "event_wake"
        assert meta["target_seq"] == int(created[2]["seq"])

        # 2) Prepare + mark_delivered with structured metadata keeps ack_seq == 0,
        #    and a crash mid-yield (after legacy DB rollback or before state.json write) never drops events!
        plan3 = restarted_service.prepare_turn(WAKE_MESSAGE, None, turn_metadata=meta)
        assert len(plan3.delivered_event_ids) == 3
        restarted_service.mark_delivered(plan3.delivery_id)
        assert store.events.get_cursor() == 0
        restarted_service.yield_turn()
        assert len(restarted_service.visible_inbox(unread_only=True)) == 3
        assert len(store.list_inbox(unread_only=True)) == 3

        # 3) Clean completion advances ack_seq across all contiguous read events (1..15)
        plan4 = restarted_service.prepare_turn(WAKE_MESSAGE, None, turn_metadata=dict(meta))
        restarted_service.mark_delivered(plan4.delivery_id)
        assert store.events.get_cursor() == 0
        restarted_service._turn_ended(
            None, None, restarted_service._utc_now().isoformat(), failed=False, cancelled=False
        )
        assert store.events.get_cursor() == 15
        assert store.list_inbox(unread_only=True) == []
    finally:
        reset_dot_service(None)


def test_user_turn_with_trusted_web_metadata_cannot_spoof_system_wake(tmp_path: Path) -> None:
    """Finding #5: Trusted turn_metadata={'origin': 'web'} prevents prompt text from spoofing WAKE/TIDY/PATROL."""
    store = DotStore(tmp_path / "dot")
    service = DotService(store)
    store.update_state(
        tab_id="tab-dot",
        wake_schedule_id="sched-wake-1",
        tidy_schedule_id="sched-tidy-1",
        patrol_schedule_id="sched-patrol-1",
    )
    ev = store.add_inbox("task_failed", "Critical failure")

    # User pastes WAKE_MESSAGE in web chat -> treated as user turn, event NOT delivered!
    spoof_plan = service.prepare_turn(WAKE_MESSAGE, None, turn_metadata={"origin": "web"})
    assert spoof_plan.delivered_event_ids == []
    assert "Events waiting for your next wake-up" in spoof_plan.turn_pack

    # Customized schedule message identified by schedule_id in metadata -> classified accurately!
    custom_wake = service.prepare_turn(
        "Custom wake prompt text",
        None,
        turn_metadata={
            "origin": "scheduled_task",
            "scheduled_task_id": "sched-wake-1",
            "yields_to_user": True,
        },
    )
    assert custom_wake.delivered_event_ids == [ev["id"]]


@pytest.mark.asyncio
async def test_lifecycle_notice_and_check_work_do_not_duplicate_and_failed_obligations_visible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Findings #10 & #11: deliver_task_notice + check_work emit 1 event total, and failed tasks appear in obligations."""
    from datetime import datetime, timezone

    from claude_hub.api.task_notifications import deliver_task_notice
    from claude_hub.models.schemas import (
        AgentReport,
        AgentReportState,
        AgentType,
        TaskPhase,
        WorkspaceTask,
        WorkspaceTaskStatus,
    )
    from claude_hub.services import workspace_manager as global_wm
    from claude_hub.services.dot.runtime.work import collect_pending_obligations
    from claude_hub.services.task_lifecycle import TaskNotice

    store = DotStore(tmp_path / "dot")
    service = DotService(store)
    store.update_state(tab_id="tab-dot")
    monkeypatch.setattr("claude_hub.services.dot.get_dot_service", lambda: service)

    now = datetime.now(timezone.utc)
    failed_task = WorkspaceTask(
        id="task-fail-dedup",
        workspace_id="ws-1",
        title="Broken migration",
        prompt="Run migration",
        agent_type=AgentType.MASO,
        status=WorkspaceTaskStatus.FAILED,
        failure_reason="Migration syntax error",
        failed_at=now,
        created_at=now,
        updated_at=now,
    )
    fail_report = AgentReport(
        id="rep-fail-1",
        workspace_id="ws-1",
        task_id=failed_task.id,
        session_id="sess-1",
        state=AgentReportState.FAILED,
        message="Migration syntax error",
        created_at=now,
    )
    monkeypatch.setitem(global_wm.tasks, failed_task.id, failed_task)
    monkeypatch.setattr(
        service,
        "_reports",
        lambda _ws_id, tid: [fail_report] if tid == failed_task.id else [],
    )
    store.upsert_work(
        failed_task.id,
        workspace_id="ws-1",
        title=failed_task.title,
        status="working",
        watched=False,
    )

    notice = TaskNotice(
        kind="attention",
        phase=TaskPhase.FAILED,
        reason="failed",
        title=failed_task.title,
        text="Migration syntax error",
    )
    outcome = await deliver_task_notice(failed_task, notice)
    assert outcome == "sent"
    assert len(store.list_inbox(unread_only=True)) == 1

    # Subsequent check_work() must NOT publish a second task_failed event!
    extra_events = await service.check_work()
    assert extra_events == 0
    assert len(store.list_inbox(unread_only=True)) == 1

    # Even though work item is now closed=True on terminal failure, morning obligation scan still surfaces it!
    obs = collect_pending_obligations(store, global_wm)
    assert [item["task_id"] for item in obs["failed"]] == [failed_task.id]


@pytest.mark.asyncio
async def test_workspace_task_effort_persists_and_materializes_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #8: WorkspaceTaskCreate.effort persists on WorkspaceTask and materializes effort env key on start."""
    from importlib import import_module
    from unittest.mock import AsyncMock, Mock

    from claude_hub.models.schemas import (
        AgentRuntimeStatus,
        AgentType,
        ManagedSession,
        ManagedSessionStatus,
        SessionKind,
        StartTaskRequest,
        Workspace,
        WorkspaceSessionRole,
        WorkspaceTaskCreate,
    )
    from claude_hub.services.workspace_manager import WorkspaceManager

    wm_mod = import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", tmp_path / "state")
    monkeypatch.setattr(WorkspaceManager, "_load_state", lambda self: None)
    monkeypatch.setattr(WorkspaceManager, "_load_scheduled_tasks", lambda self: None)
    wm = WorkspaceManager()
    ws_dir = tmp_path / "repo"
    ws_dir.mkdir()
    now = wm._runtime_now()
    wm.workspaces["ws-eff"] = Workspace(
        id="ws-eff",
        name="EffortRepo",
        path=str(ws_dir),
        default_branch="main",
        session_prefix="ws-eff",
        created_at=now,
        updated_at=now,
    )
    wm._save_state = Mock()  # type: ignore[method-assign]
    wm._refresh_session_statuses = AsyncMock()  # type: ignore[method-assign]
    wm.dispatch_workspace = AsyncMock()  # type: ignore[method-assign]

    task = wm.create_task(
        "ws-eff",
        WorkspaceTaskCreate(
            title="High effort codex task",
            prompt="Check reasoning effort env",
            agent_type=AgentType.CODEX,
            model="gpt-5.4",
            effort="xhigh",
            session_kind=SessionKind.CHAT,
        ),
    )
    assert task.effort == "xhigh"

    captured_req = {}

    async def _fake_ensure(workspace_id: str, req: Any) -> ManagedSession:
        captured_req["env"] = dict(req.env or {})
        sess = ManagedSession(
            id="ephem-sess-1",
            workspace_id=workspace_id,
            tab_id="tab-ephem-1",
            role=WorkspaceSessionRole.ORCHESTRATOR,
            agent_type=req.agent_type,
            session_kind=req.session_kind,
            status=ManagedSessionStatus.IDLE,
            runtime_status=AgentRuntimeStatus.IDLE,
            title="ephem",
            workspace_path=str(ws_dir),
            tmux_session="",
            ephemeral=True,
            caller_owned_ephemeral=True,
            env=dict(req.env or {}),
            created_at=now,
            updated_at=now,
        )
        wm.sessions[sess.id] = sess
        return sess

    monkeypatch.setattr(wm, "ensure_workspace_agent", _fake_ensure)
    started = await wm.start_task(task.id, StartTaskRequest())
    assert started.effort == "xhigh"
    assert captured_req["env"].get("CODEX_MODEL") == "gpt-5.4"
    assert captured_req["env"].get("CODEX_REASONING_EFFORT") == "xhigh"

    # MASO base model + effort="high" resolves advertised variant ID into MASO_MODEL on start_task
    from claude_hub.models import StreamModelOption

    async def _fake_maso_probe(env=None):
        return (
            "http://localhost:9999",
            [
                StreamModelOption.model_validate(
                    {
                        "id": "model-alpha",
                        "label": "Alpha",
                        "supported_reasoning_efforts": [
                            {
                                "id": "high",
                                "label": "High",
                                "provider_model_id": "model-alpha_reasoning_high",
                            }
                        ],
                    }
                )
            ],
            "model-alpha",
        )

    monkeypatch.setattr(
        "claude_hub.services.cross_reviewer.discover_maso_service", _fake_maso_probe
    )
    maso_task = wm.create_task(
        "ws-eff",
        WorkspaceTaskCreate(
            title="High effort maso task",
            prompt="Check MASO variant resolution",
            agent_type=AgentType.MASO,
            session_kind=SessionKind.CHAT,
            model="model-alpha",
            effort="high",
        ),
    )
    captured_req.clear()
    await wm.start_task(maso_task.id, StartTaskRequest())
    assert captured_req["env"].get("MASO_MODEL") == "model-alpha_reasoning_high"


@pytest.mark.asyncio
async def test_r2_triage_migration_marker_and_schedule_name_safety_and_notice_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 2 #2, #3, #4, #5: Durable triage migration marker, non-system schedule name safety, and failed-review / review_skipped / agent_needs_input dedup."""
    import sqlite3
    from datetime import datetime, timezone

    from claude_hub.api.task_notifications import deliver_task_notice
    from claude_hub.models.schemas import (
        AgentReport,
        AgentReportState,
        AgentType,
        TaskPhase,
        WorkspaceTask,
        WorkspaceTaskMode,
        WorkspaceTaskStatus,
    )
    from claude_hub.services import workspace_manager as global_wm
    from claude_hub.services.feishu_realtime_agent import RealtimeDecision
    from claude_hub.services.feishu_realtime_delivery import (
        _TRIAGE_MIGRATED,
        _forget_delivery,
        _read_delivery,
    )
    from claude_hub.services.task_lifecycle import TaskNotice

    # #2: Durable _migrations marker prevents resurrecting forgotten triage rows after restart
    dot_home = tmp_path / "dot"
    dot_home.mkdir(parents=True)
    with sqlite3.connect(dot_home / "index.sqlite.events") as db:
        db.execute(
            "CREATE TABLE realtime_triage (key TEXT PRIMARY KEY, decision TEXT NOT NULL, notified INTEGER NOT NULL DEFAULT 0, followup_due INTEGER NOT NULL DEFAULT 0)"
        )
        dec = RealtimeDecision(decision="investigate", summary="Investigate once")
        db.execute(
            "INSERT INTO realtime_triage VALUES (?, ?, 1, 1)", ("msg-once", dec.model_dump_json())
        )
        db.commit()

    store = DotStore(dot_home)
    assert _read_delivery(store, "msg-once").followup_due is True
    _forget_delivery(store, "msg-once")
    assert _read_delivery(store, "msg-once").decision is None
    # Simulate process restart clearing in-memory _TRIAGE_MIGRATED
    _TRIAGE_MIGRATED.clear()
    assert _read_delivery(store, "msg-once").decision is None

    # #3: Ordinary user schedule named "Morning summary" or "Tidy imports" must NOT classify as system turn
    service = DotService(store)
    store.update_state(
        tab_id="tab-dot",
        wake_schedule_id="sys-wake",
        tidy_schedule_id="sys-tidy",
        patrol_schedule_id="sys-patrol",
    )
    ev = store.add_inbox("task_ready", "Pending wake item")
    for user_sched_name in ("Morning summary", "Tidy imports"):
        plan = service.prepare_turn(
            "Summarize my repo",
            None,
            turn_metadata={
                "origin": "scheduled_task",
                "scheduled_task_id": "user-sched-99",
                "scheduled_task_name": user_sched_name,
            },
        )
        assert plan.delivered_event_ids == []

    store.mark_inbox_read([ev["id"]])

    # #4: Post-commit projection on review_failed_not_resumed must NOT suppress the subsequent lifecycle notice
    monkeypatch.setattr("claude_hub.services.dot.get_dot_service", lambda: service)
    now = datetime.now(timezone.utc)
    rev_fail_task = WorkspaceTask(
        id="task-rev-fail",
        workspace_id="ws-1",
        title="Needs review fix",
        prompt="Fix bug",
        agent_type=AgentType.MASO,
        status=WorkspaceTaskStatus.REVIEW,
        created_at=now,
        updated_at=now,
    )
    rev_fail_rep = AgentReport(
        id="rep-rev-fail-1",
        workspace_id="ws-1",
        task_id=rev_fail_task.id,
        session_id="rev-sess-1",
        state=AgentReportState.REVIEW_FAILED,
        message="Missing edge-case test",
        created_at=now,
    )
    monkeypatch.setitem(global_wm.tasks, rev_fail_task.id, rev_fail_task)
    monkeypatch.setattr(
        service,
        "_reports",
        lambda _ws, tid: [rev_fail_rep] if tid == rev_fail_task.id else [],
    )
    store.upsert_work(
        rev_fail_task.id, workspace_id="ws-1", title=rev_fail_task.title, status="review"
    )
    assert service.on_workspace_task_committed(rev_fail_task) == 0
    notice_rf = TaskNotice(
        kind="attention",
        phase=TaskPhase.NEEDS_USER,
        reason="review_failed_not_resumed",
        title=rev_fail_task.title,
        text="Review failed",
    )
    assert await deliver_task_notice(rev_fail_task, notice_rf) == "sent"
    assert len(store.list_inbox(unread_only=True)) == 1
    store.mark_inbox_read([i["id"] for i in store.list_inbox(unread_only=True)])

    # #5a: DIRECT / review_skipped completion emits 1 `task_ready` event even when post-commit hook runs first
    direct_task = WorkspaceTask(
        id="task-direct-1",
        workspace_id="ws-1",
        title="Direct change",
        prompt="Quick edit",
        agent_type=AgentType.MASO,
        task_mode=WorkspaceTaskMode.DIRECT,
        status=WorkspaceTaskStatus.REVIEW,
        created_at=now,
        updated_at=now,
    )
    direct_rep = AgentReport(
        id="rep-direct-1",
        workspace_id="ws-1",
        task_id=direct_task.id,
        session_id="sess-d1",
        state=AgentReportState.COMPLETED,
        message="Completed direct change",
        created_at=now,
    )
    monkeypatch.setitem(global_wm.tasks, direct_task.id, direct_task)
    monkeypatch.setattr(
        service,
        "_reports",
        lambda _ws, tid: [direct_rep] if tid == direct_task.id else [],
    )
    store.upsert_work(
        direct_task.id, workspace_id="ws-1", title=direct_task.title, status="working"
    )
    assert service.on_workspace_task_committed(direct_task) == 1
    assert (
        await deliver_task_notice(
            direct_task,
            TaskNotice(
                kind="attention",
                phase=TaskPhase.AWAITING_ACCEPTANCE,
                reason="review_skipped",
                title=direct_task.title,
                text="Finished",
            ),
        )
        == "sent"
    )
    assert [i["kind"] for i in store.list_inbox(unread_only=True)] == ["task_ready"]
    store.mark_inbox_read([i["id"] for i in store.list_inbox(unread_only=True)])

    # #5b: Worker question (`agent_needs_input`) maps to `task_needs_input` and emits 1 event total
    ask_task = WorkspaceTask(
        id="task-ask-1",
        workspace_id="ws-1",
        title="Clarify spec",
        prompt="Build feature",
        agent_type=AgentType.MASO,
        status=WorkspaceTaskStatus.WORKING,
        created_at=now,
        updated_at=now,
    )
    ask_rep = AgentReport(
        id="rep-ask-1",
        workspace_id="ws-1",
        task_id=ask_task.id,
        session_id="sess-a1",
        state=AgentReportState.NEEDS_INPUT,
        message="Which endpoint should we target?",
        created_at=now,
    )
    monkeypatch.setitem(global_wm.tasks, ask_task.id, ask_task)
    monkeypatch.setattr(
        service,
        "_reports",
        lambda _ws, tid: [ask_rep] if tid == ask_task.id else [],
    )
    store.upsert_work(ask_task.id, workspace_id="ws-1", title=ask_task.title, status="working")
    assert service.on_workspace_task_committed(ask_task) == 1
    assert (
        await deliver_task_notice(
            ask_task,
            TaskNotice(
                kind="attention",
                phase=TaskPhase.NEEDS_USER,
                reason="agent_needs_input",
                title=ask_task.title,
                text="Agent waiting",
            ),
        )
        == "sent"
    )
    assert [i["kind"] for i in store.list_inbox(unread_only=True)] == ["task_needs_input"]


@pytest.mark.asyncio
async def test_receive_hub_notice_persists_inbox_before_work_markers_and_delegate_replay_stability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services import workspace_manager as global_wm
    from claude_hub.services.workspace_manager import WorkspaceManager

    dot_home = tmp_path / "dot_home"
    store = DotStore(dot_home)
    store.ensure()
    service = DotService(store)

    now = datetime.now()
    failed_task = WorkspaceTask(
        id="task-fail-retry",
        workspace_id="ws-1",
        title="Deploy check",
        prompt="Run check",
        agent_type=AgentType.MASO,
        status=WorkspaceTaskStatus.FAILED,
        failure_reason=" crashed ",
        created_at=now,
        updated_at=now,
        completed_at=now,
    )
    monkeypatch.setitem(global_wm.tasks, failed_task.id, failed_task)
    monkeypatch.setattr(service, "_reports", lambda _ws, _tid: [])
    store.upsert_work(
        failed_task.id, workspace_id="ws-1", title=failed_task.title, status="working"
    )

    real_add_inbox = store.add_inbox
    calls = {"n": 0}

    def flaky_add_inbox(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated sqlite transient failure")
        return real_add_inbox(*args, **kwargs)

    store.update_state(tab_id="tab-dot-retry")
    monkeypatch.setattr(store, "add_inbox", flaky_add_inbox)
    with pytest.raises(RuntimeError, match="simulated sqlite transient failure"):
        await service.receive_hub_notice(
            failed_task.id,
            kind="task_failed",
            text="Task failed",
            key=f"task_failed:{failed_task.id}",
        )

    # Work item was NOT prematurely marked announced or closed when add_inbox failed
    mid_work = store.get_work(failed_task.id)
    assert mid_work is not None
    assert mid_work.get("closed") is not True
    assert mid_work.get("announced_status") != "failed"

    # Subsequent retry delivers the event cleanly and closes work
    assert await service.receive_hub_notice(
        failed_task.id,
        kind="task_failed",
        text="Task failed",
        key=f"task_failed:{failed_task.id}",
    )
    inbox_after = store.list_inbox(unread_only=True)
    assert len(inbox_after) == 1
    assert inbox_after[0]["kind"] == "task_failed"
    final_work = store.get_work(failed_task.id)
    assert final_work is not None and final_work["closed"] is True

    # Delegate replay keeps original request_key identity even if automatic priority routing shifts
    from importlib import import_module
    from unittest.mock import AsyncMock, Mock

    from claude_hub.models.schemas import Workspace

    wm_mod = import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", tmp_path / "ws_store")
    monkeypatch.setattr(WorkspaceManager, "_load_state", lambda self: None)
    monkeypatch.setattr(WorkspaceManager, "_load_scheduled_tasks", lambda self: None)
    wm = WorkspaceManager()
    wm._save_state = Mock()  # type: ignore[method-assign]
    wm._refresh_session_statuses = AsyncMock()  # type: ignore[method-assign]
    wm.dispatch_workspace = AsyncMock()  # type: ignore[method-assign]
    ws_dir = tmp_path / "repo"
    ws_dir.mkdir()
    ws = Workspace(
        id="ws-replay-1",
        name="repo",
        path=str(ws_dir),
        default_branch="main",
        session_prefix="ws-replay-1",
        created_at=now,
        updated_at=now,
    )
    wm.workspaces[ws.id] = ws
    import claude_hub.services as services_pkg

    monkeypatch.setattr(services_pkg, "workspace_manager", wm)

    targets = iter([("codex", "gpt-5.4", "high"), ("claude", "claude-sonnet-4-6", None)])

    async def shifting_target(*, readonly: bool = False):
        return next(targets)

    monkeypatch.setattr(
        "claude_hub.services.dot.runtime.work._resolve_default_delegate_target",
        shifting_target,
    )

    async def _non_git(_p: str) -> bool:
        return True

    monkeypatch.setattr(
        "claude_hub.services.work_pipeline.is_confirmed_non_git_directory",
        _non_git,
    )

    first = await service.delegate(
        workspace_id=ws.id,
        title="Investigate logs",
        goal="Inspect recent errors",
        done_when=["Summarized root cause"],
        readonly=True,
        start=False,
        confirm=True,
        request_key="req-stable-1",
        actor_key="actor-1",
    )
    second = await service.delegate(
        workspace_id=ws.id,
        title="Investigate logs",
        goal="Inspect recent errors",
        done_when=["Summarized root cause"],
        readonly=True,
        start=False,
        confirm=True,
        request_key="req-stable-1",
        actor_key="actor-1",
    )
    assert first["held"] is False
    assert second["held"] is False
    assert second["work"]["task_id"] == first["work"]["task_id"]
    assert second["work"]["agent_type"] == "codex"
    assert len(wm.tasks) == 1

    # Explicit `--model` without `--agent` preserves Codex default rather than routing to Claude
    explicit_model_res = await service.delegate(
        workspace_id=ws.id,
        title="Explicit model task",
        goal="Run with explicit model",
        done_when=["Verified model"],
        model="gpt-5.4",
        readonly=True,
        start=False,
        confirm=True,
        actor_key="actor-1",
    )
    assert explicit_model_res["work"]["agent_type"] == "codex"

    # Stale auto-accept notice does NOT close a resumed readonly task
    from claude_hub.api.task_notifications import _auto_accept_readonly_task

    resumed_ro_id = explicit_model_res["work"]["task_id"]
    stale_snapshot = wm.tasks[resumed_ro_id].model_copy(
        update={
            "status": WorkspaceTaskStatus.REVIEW,
            "review_cycle": 1,
            "human_acceptance_requested_at": now,
        }
    )
    wm.tasks[resumed_ro_id] = wm.tasks[resumed_ro_id].model_copy(
        update={
            "status": WorkspaceTaskStatus.WORKING,
            "review_cycle": 2,
            "human_acceptance_requested_at": None,
        }
    )
    await _auto_accept_readonly_task(stale_snapshot, service)
    assert wm.tasks[resumed_ro_id].status == WorkspaceTaskStatus.WORKING

    # Final-review notice selects the reviewed worker return (<= review_requested_at), ignoring later progress
    from datetime import timedelta

    rev_req_at = now
    reviewed_task = WorkspaceTask(
        id="task-rev-bounded",
        workspace_id="ws-1",
        title="Bounded review card",
        prompt="Ship bounded fix",
        agent_type=AgentType.MASO,
        status=WorkspaceTaskStatus.REVIEW,
        review_cycle=1,
        reviewed_cycle=1,
        review_requested_at=rev_req_at,
        review_completed_at=rev_req_at + timedelta(seconds=10),
        created_at=now - timedelta(seconds=30),
        updated_at=rev_req_at + timedelta(seconds=10),
    )
    reviewed_return = AgentReport(
        id="rep-ret-1",
        workspace_id="ws-1",
        task_id=reviewed_task.id,
        session_id="w-1",
        state=AgentReportState.COMPLETED,
        message="Reviewed deliverable result",
        review_cycle=1,
        created_at=rev_req_at - timedelta(seconds=2),
    )
    late_progress = AgentReport(
        id="rep-prog-late",
        workspace_id="ws-1",
        task_id=reviewed_task.id,
        session_id="w-1",
        state=AgentReportState.WORKING,
        message="Late heartbeat after completion",
        review_cycle=1,
        created_at=rev_req_at + timedelta(seconds=5),
    )
    review_pass_rep = AgentReport(
        id="rep-rev-pass",
        workspace_id="ws-1",
        task_id=reviewed_task.id,
        session_id="r-1",
        state=AgentReportState.REVIEW_PASSED,
        message="Independent review passed cleanly",
        review_cycle=1,
        created_at=rev_req_at + timedelta(seconds=10),
    )
    wm.tasks[reviewed_task.id] = reviewed_task
    monkeypatch.setattr(
        service,
        "_reports",
        lambda _ws, tid: (
            [reviewed_return, late_progress, review_pass_rep] if tid == reviewed_task.id else []
        ),
    )
    store.upsert_work(
        reviewed_task.id, workspace_id="ws-1", title=reviewed_task.title, status="review"
    )
    assert await service.receive_hub_notice(
        reviewed_task.id,
        kind="task_review_passed",
        text="Review passed",
        key=f"task_review_passed:{reviewed_task.id}:1",
    )
    rev_work = store.get_work(reviewed_task.id)
    assert rev_work is not None
    saved_card = store.get_card(rev_work["result_card"])
    assert saved_card is not None
    assert "Reviewed deliverable result" in saved_card.body
    assert "Late heartbeat after completion" not in saved_card.body


def test_legacy_three_column_triage_migration_preserves_followup_due(
    tmp_path: Path,
) -> None:
    import json
    import sqlite3

    from claude_hub.services.feishu_realtime_delivery import (
        _TRIAGE_MIGRATED,
        _read_delivery,
    )

    dot_dir = tmp_path / "dot_3col"
    dot_dir.mkdir(parents=True)
    legacy_db = dot_dir / "index.sqlite.events"
    with sqlite3.connect(legacy_db) as ldb:
        ldb.execute(
            "CREATE TABLE realtime_triage (key TEXT PRIMARY KEY, decision TEXT NOT NULL, notified INTEGER NOT NULL DEFAULT 0)"
        )
        ldb.execute(
            "INSERT INTO realtime_triage (key, decision, notified) VALUES (?, ?, ?)",
            (
                "msg-3col-1",
                json.dumps({"decision": "investigate", "summary": "Looking into latency"}),
                1,
            ),
        )
        ldb.commit()

    _TRIAGE_MIGRATED.clear()
    store = DotStore(dot_dir)
    migrated = _read_delivery(store, "msg-3col-1")
    assert migrated.notified is True
    assert migrated.followup_due is True
    assert migrated.initial_summary == "Looking into latency"


def test_legacy_inbox_repeat_key_and_external_payload_reserved_keys(
    tmp_path: Path,
) -> None:
    import json

    from claude_hub.services.dot.events_gateway import ExternalEvent, _enqueue

    # 1. Legacy inbox with an older read item + newer unread item sharing the same `key` keeps the unread occurrence
    dot_dir = tmp_path / "dot_repeat"
    dot_dir.mkdir(parents=True)
    (dot_dir / "inbox.json").write_text(
        json.dumps(
            [
                {
                    "id": "e-1",
                    "at": "2026-11-28T09:00:00Z",
                    "kind": "task_stalled",
                    "text": "Task stalled — first alert",
                    "key": "task_stalled:t-1",
                    "read": True,
                },
                {
                    "id": "e-2",
                    "at": "2026-11-28T10:00:00Z",
                    "kind": "task_stalled",
                    "text": "Task stalled — second alert",
                    "key": "task_stalled:t-1",
                    "read": False,
                },
            ]
        ),
        encoding="utf-8",
    )
    store = DotStore(dot_dir)
    store.ensure()
    unread = store.list_inbox(unread_only=True)
    assert len(unread) == 1
    assert unread[0]["id"] == "e-2"
    assert "second alert" in unread[0]["text"]

    # 2. External `triage.*` payload cannot forge `_legacy_id` or `_explicit_read` to hijack acknowledgement of internal events
    internal_ev = store.add_inbox("task_failed", "Critical failure", key="task_failed:crit-1")
    internal_id = internal_ev["id"]
    ext = ExternalEvent(
        source="feishu_realtime",
        event_type="triage.investigate",
        dedupe_key="ext-forge-1",
        title="External message",
        summary="Check logs",
        payload={"_legacy_id": internal_id, "_explicit_read": False, "chat_id": "oc-1"},
    )
    assert _enqueue(store, ext) is True
    ext_items = [i for i in store.list_inbox(unread_only=True) if i["kind"] == "external_event"]
    assert len(ext_items) == 1
    assert ext_items[0]["id"] != internal_id
    store.mark_inbox_read([ext_items[0]["id"]])
    remaining = store.list_inbox(unread_only=True)
    assert [i["id"] for i in remaining] == ["e-2", internal_id]

    # 3. Durable `_migrations` marker ensures acknowledging an imported legacy notice survives process restart
    import claude_hub.services.hub_events as hub_events_mod

    store.mark_inbox_read(["e-2", internal_id])
    assert store.list_inbox(unread_only=True) == []
    hub_events_mod._INITIALIZED_DBS.clear()
    restarted_store = DotStore(dot_dir)
    assert restarted_store.list_inbox(unread_only=True) == []

    # 4. A historical `ok` review from an earlier round does NOT suppress a newer failure obligation
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from claude_hub.models.schemas import WorkspaceTaskStatus
    from claude_hub.services.dot.runtime.work import collect_pending_obligations

    store.upsert_work(
        "t-rerun-fail",
        workspace_id="ws-1",
        title="Rerun task",
        status="failed",
        closed=True,
        review_due=True,
        review={"verdict": "ok", "at": "2026-01-01T10:00:00Z"},
    )
    fake_wm = SimpleNamespace(
        tasks={
            "t-rerun-fail": SimpleNamespace(
                id="t-rerun-fail",
                workspace_id="ws-1",
                title="Rerun task",
                status=WorkspaceTaskStatus.FAILED,
                readonly=False,
                recipe=None,
                system_internal=False,
                failed_at=datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc),
                started_at=datetime(2026, 1, 2, 11, 0, tzinfo=timezone.utc),
            )
        },
        sessions={},
        reports={},
        workspaces={},
    )
    obs = collect_pending_obligations(store, fake_wm)
    assert [f["task_id"] for f in obs["failed"]] == ["t-rerun-fail"]

    # 5. Corrupt `index.sqlite.events` does NOT cause `inbox.json` to re-run and resurrect acknowledged notices
    dot_partial = tmp_path / "dot_partial"
    dot_partial.mkdir(parents=True)
    (dot_partial / "inbox.json").write_text(
        json.dumps(
            [
                {
                    "id": "ep-1",
                    "at": "2026-11-28T10:00:00Z",
                    "kind": "task_ready",
                    "text": "Partial migration item",
                    "key": "task_ready:partial-1",
                    "read": False,
                }
            ]
        ),
        encoding="utf-8",
    )
    (dot_partial / "index.sqlite.events").write_bytes(b"corrupt-not-sqlite")
    hub_events_mod._INITIALIZED_DBS.clear()
    partial_store = DotStore(dot_partial)
    assert [i["id"] for i in partial_store.list_inbox(unread_only=True)] == ["ep-1"]
    partial_store.mark_inbox_read(["ep-1"])
    assert partial_store.list_inbox(unread_only=True) == []
    hub_events_mod._INITIALIZED_DBS.clear()
    assert DotStore(dot_partial).list_inbox(unread_only=True) == []

    # 6. Exact lexical match in title/summary stays above `min_relevance=1.0` across N=2 -> N=3 corpus growth
    idx_store = DotStore(tmp_path / "dot_bm25")
    idx_store.ensure()
    idx = DotIndex(idx_store)
    idx_store.save_card(Card(id="c-1", kind="user", title="sqlite", summary="", body=""))
    idx_store.save_card(Card(id="c-2", kind="user", title="docker", summary="", body=""))
    assert [h.id for h in idx.search("sqlite", min_relevance=1.0)] == ["c-1"]
    idx_store.save_card(Card(id="c-3", kind="user", title="redis", summary="", body=""))
    assert [h.id for h in idx.search("sqlite", min_relevance=1.0)] == ["c-1"]
