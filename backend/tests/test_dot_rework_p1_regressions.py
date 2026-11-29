"""Regression tests for Cycle 2 independent reviewer findings (P1 #4, #5, #6)."""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from claude_hub.models.schemas import (
    AgentReportCreate,
    AgentReportState,
    AgentType,
    ManagedSession,
    ManagedSessionStatus,
    ReviewDecision,
    ScheduledTaskCreate,
    ScheduledTaskUpdate,
    SessionKind,
    TaskSourceReference,
    Workspace,
    WorkspaceSessionRole,
    WorkspaceTaskCreate,
    WorkspaceTaskMode,
    WorkspaceTaskStatus,
)
from claude_hub.services.dot import DotService, DotStore, reset_dot_service
from claude_hub.services.dot.context import recall_worker_preferences
from claude_hub.services.dot.prompts import MORNING_PATROL_CRON, MORNING_PATROL_MESSAGE
from claude_hub.services.dot.runtime.work import DotWorkService
from claude_hub.services.dot.store import Card
from claude_hub.services.workspace_manager import WorkspaceManager


@pytest.mark.asyncio
async def test_subtractive_cleanup_no_report_diff_polling_and_immediate_post_commit_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #4: _sync_tracked_item / _watch_own_tasks polling are removed and Workspace commits push immediately."""
    assert not hasattr(DotWorkService, "_sync_tracked_item")
    assert not hasattr(DotWorkService, "_watch_own_tasks")

    wm_mod = import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", tmp_path / "state")
    monkeypatch.setattr(WorkspaceManager, "_load_state", lambda self: None)
    monkeypatch.setattr(WorkspaceManager, "_load_scheduled_tasks", lambda self: None)
    wm = WorkspaceManager()
    wm._save_state = Mock()  # type: ignore[method-assign]
    wm._save_workspace_state = Mock()  # type: ignore[method-assign]
    wm.dispatch_workspace = AsyncMock()  # type: ignore[method-assign]

    import claude_hub.services as services_pkg

    monkeypatch.setattr(services_pkg, "workspace_manager", wm)
    monkeypatch.setattr(wm_mod, "workspace_manager", wm)

    ws_dir = tmp_path / "repo"
    ws_dir.mkdir()
    now = wm._runtime_now()
    wm.workspaces["ws-push"] = Workspace(
        id="ws-push",
        name="PushRepo",
        path=str(ws_dir),
        default_branch="main",
        session_prefix="ws-push",
        created_at=now,
        updated_at=now,
    )

    dot = DotService(DotStore(tmp_path / "dot"))
    dot.store.ensure()
    dot.store.update_state(tab_id="dot-tab-push")
    reset_dot_service(dot)
    try:
        # 1. Task created from Dot's Chat tab is auto-watched immediately on creation (no check_work poll)
        created = wm.create_task(
            "ws-push",
            WorkspaceTaskCreate(
                title="Direct chat task",
                prompt="Implement helper",
                agent_type=AgentType.CLAUDE,
                task_mode=WorkspaceTaskMode.DIRECT,
                source=TaskSourceReference(kind="chat", tab_id="dot-tab-push"),
            ),
        )
        watched = dot.store.get_work(created.id)
        assert watched is not None and watched["watched"] is True

        # 2. Mutating wm.tasks in-memory WITHOUT committing proves check_work() does NOT poll tasks/reports
        sess = ManagedSession(
            id="sess-push-1",
            workspace_id="ws-push",
            tab_id="tab-sess-1",
            role=WorkspaceSessionRole.ORCHESTRATOR,
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            status=ManagedSessionStatus.WORKING,
            title="Worker 1",
            workspace_path=str(ws_dir),
            tmux_session="",
            task_id=created.id,
            current_task_id=created.id,
            created_at=now,
            updated_at=now,
        )
        wm.sessions[sess.id] = sess
        wm.tasks[created.id] = created.model_copy(
            update={
                "status": WorkspaceTaskStatus.WORKING,
                "session_id": sess.id,
                "started_at": now,
            }
        )
        assert await dot.check_work() == 0
        assert dot.store.list_inbox() == []

        # 3. Committing a worker COMPLETED report via create_report pushes `task_ready` immediately
        await wm.create_report(
            sess.id,
            AgentReportCreate(
                task_id=created.id,
                state=AgentReportState.COMPLETED,
                message="Finished helper implementation.",
                summary_zh="已完成辅助函数实现并通过单测。",
                review_decision=ReviewDecision.SKIP,
                review_reason="Direct mode verified",
                call_id="push-complete-1",
            ),
        )
        events = dot.store.list_inbox()
        assert [e["kind"] for e in events] == ["task_ready"]
        assert "已完成辅助函数实现并通过单测" in events[0]["text"]

        # 4. Deleting an active tracked task emits `task_missing` immediately without check_work()
        to_delete = wm.create_task(
            "ws-push",
            WorkspaceTaskCreate(
                title="Ephemeral task",
                prompt="Scratch check",
                agent_type=AgentType.CLAUDE,
                source=TaskSourceReference(kind="chat", tab_id="dot-tab-push"),
            ),
        )
        assert dot.store.get_work(to_delete.id) is not None
        dot.store.mark_inbox_read()
        wm.delete_task(to_delete.id)
        del_events = dot.store.list_inbox()
        assert [e["kind"] for e in del_events] == ["task_missing"]
        assert dot.store.get_work(to_delete.id)["closed"] is True  # type: ignore[index]
    finally:
        reset_dot_service(None)


def test_standing_morning_patrol_lifecycle_scan_and_preference_recall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #5: ensure_schedules creates Morning Patrol by default, and patrol turn scans obligations + recalls preferences."""
    from claude_hub.services import workspace_manager

    schedules: dict[str, Any] = {}

    def create_sched(payload: ScheduledTaskCreate) -> SimpleNamespace:
        sid = f"sched-{len(schedules) + 1}"
        item = SimpleNamespace(
            id=sid,
            name=payload.name,
            tab_id=payload.tab_id,
            kind=payload.kind,
            cron=payload.cron,
            interval_seconds=payload.interval_seconds,
            message=payload.message,
            enabled=True,
            agent_type=AgentType.MASO,
        )
        schedules[sid] = item
        return item

    def update_sched(sid: str, payload: ScheduledTaskUpdate) -> None:
        for k, v in payload.model_dump(exclude_unset=True).items():
            setattr(schedules[sid], k, v)

    monkeypatch.setattr(workspace_manager, "scheduled_tasks", schedules)
    monkeypatch.setattr(workspace_manager, "create_scheduled_task", create_sched)
    monkeypatch.setattr(workspace_manager, "update_scheduled_task", update_sched)

    dot = DotService(DotStore(tmp_path / "dot"))
    dot.store.ensure()
    dot.store.update_state(tab_id="dot-tab-patrol")
    dot.ensure_schedules("dot-tab-patrol")

    state = dot.store.read_state()
    patrol_id = state.get("patrol_schedule_id")
    assert isinstance(patrol_id, str) and patrol_id in schedules
    assert schedules[patrol_id].cron == MORNING_PATROL_CRON
    assert schedules[patrol_id].message == MORNING_PATROL_MESSAGE

    # Save a contextual preference card matching an active obligation / Focus item
    dot.store.save_card(
        Card(
            id="u-patrol-pref",
            kind="user",
            title="KVCache migration deployment preference",
            summary="Always verify canary metrics before approving KVCache rollout",
            body="Check canary P99 latency before accepting KVCache rollout tasks.",
            scope="contextual",
            shared_with_workers=False,
        )
    )
    dot.store.add_focus(
        "Approve KVCache migration rollout",
        priority=1,
        waiting_on="user",
    )
    monkeypatch.setattr(workspace_manager, "tasks", {})

    # Chat turn recalls the card
    chat_plan = dot.prepare_turn(
        "Any update on KVCache migration?",
        "conv-patrol-1",
        turn_metadata={"origin": "web"},
    )
    assert "u-patrol-pref" in chat_plan.turn_pack

    # Patrol turn runs live obligation scan, emits `system.morning_patrol`, recalls preference,
    # and advances remind_count ONLY on uninterrupted completion (not during retried/cancelled prep)!
    fake_run = SimpleNamespace(id="run-patrol-1", scheduled_task_id=patrol_id)
    fake_sched = schedules[patrol_id]
    reset_dot_service(dot)
    try:
        patrol_meta = workspace_manager._scheduled_intent_metadata(fake_run, fake_sched)  # type: ignore[arg-type]
        assert patrol_meta["system_turn_kind"] == "patrol"
        patrol_plan = dot.prepare_turn(
            MORNING_PATROL_MESSAGE,
            "conv-patrol-1",
            turn_metadata=patrol_meta,
        )
    finally:
        reset_dot_service(None)

    assert "system.morning_patrol" in patrol_plan.turn_pack
    assert "Pending obligations: 1 Focus item(s) waiting on user" in patrol_plan.turn_pack
    assert "u-patrol-pref" in patrol_plan.turn_pack
    assert dot.store.list_focus()[0]["remind_count"] == 0
    # Cancelled patrol turn does NOT burn reminder allowance
    dot._turn_ended(None, None, "2099-01-01T00:00:00Z", failed=False, cancelled=True)
    assert dot.store.list_focus()[0]["remind_count"] == 0
    # Re-prepared patrol turn that finishes uninterrupted advances remind_count once per day
    dot.prepare_turn(
        MORNING_PATROL_MESSAGE,
        "conv-patrol-1",
        turn_metadata=dict(patrol_meta),
    )
    dot._turn_ended(None, None, "2099-01-01T00:01:00Z", failed=False, cancelled=False)
    assert dot.store.list_focus()[0]["remind_count"] == 1
    # Same-day second completion is idempotent
    dot.prepare_turn(
        MORNING_PATROL_MESSAGE,
        "conv-patrol-1",
        turn_metadata=dict(patrol_meta),
    )
    dot._turn_ended(None, None, "2099-01-01T00:02:00Z", failed=False, cancelled=False)
    assert dot.store.list_focus()[0]["remind_count"] == 1


def test_five_always_shared_guardrails_injected_deterministically_into_worker_and_reviewer(
    tmp_path: Path,
) -> None:
    """P1 #6: 5 active `always + shared_with_workers` guardrails are ALL represented in Worker and Reviewer blocks."""
    store = DotStore(tmp_path / "dot")
    store.ensure()

    guardrail_ids: list[str] = []
    for idx in range(1, 6):
        cid = f"u-guardrail-{idx}"
        guardrail_ids.append(cid)
        store.save_card(
            Card(
                id=cid,
                kind="user",
                title=f"Standing engineering guardrail #{idx} for repository safety",
                summary=f"Mandatory rule #{idx}: enforce strict verification and clean worktree isolation.",
                body=(
                    f"Detailed rule #{idx}: always run verify.sh check-staged, preserve unrelated "
                    f"files, never develop on main directly, and verify edge cases ({'x' * 140})."
                ),
                scope="always",
                shared_with_workers=True,
                importance=5,
            )
        )

    store.save_card(
        Card(
            id="k-contextual-sqlite",
            kind="knowledge",
            title="SQLite WAL migration convention",
            summary="Use WAL mode on storage.sqlite3",
            body="Enable WAL mode and busy_timeout on SQLite connections.",
            scope="workspace:ws-guard",
            shared_with_workers=True,
        )
    )

    worker_block = recall_worker_preferences(
        "ws-guard",
        "GuardRepo",
        "Add SQLite WAL migration table",
        writable=True,
        store=store,
    )
    reviewer_block = recall_worker_preferences(
        "ws-guard",
        "GuardRepo",
        "Review SQLite WAL migration table",
        writable=False,
        store=store,
    )

    for cid in guardrail_ids:
        assert cid in worker_block, f"Missing mandatory guardrail {cid} in worker block"
        assert cid in reviewer_block, f"Missing mandatory guardrail {cid} in reviewer block"
    assert "k-contextual-sqlite" in worker_block
    assert "k-contextual-sqlite" in reviewer_block
    assert len(worker_block) <= 1800
    assert len(reviewer_block) <= 1800

    # Extreme corpus (100 always+shared_with_workers cards) stays strictly within _WORKER_PREF_TOTAL_CHARS (1800)
    # and emits an explicit `claude-hub dot show <id>` overflow pointer rather than unbounded prompt bloat.
    for idx in range(6, 101):
        store.save_card(
            Card(
                id=f"u-guardrail-{idx}",
                kind="user",
                title=f"Bulk standing rule #{idx}",
                summary=f"Rule summary #{idx}",
                body=f"Rule body #{idx} " + ("y" * 120),
                scope="always",
                shared_with_workers=True,
                importance=3,
            )
        )
    bounded_block = recall_worker_preferences(
        "ws-guard",
        "GuardRepo",
        "Add SQLite WAL migration table",
        writable=True,
        store=store,
    )
    assert len(bounded_block) <= 1800
    assert "claude-hub dot show <id>" in bounded_block


@pytest.mark.asyncio
async def test_cross_review_reserve_across_cli_fallbacks_and_strict_unknown_model_rejection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Astra P1 #1 & #2: resolve_cross_reviewer_target honors reserve across CLI fallbacks and rejects unpinned/auto models."""
    from claude_hub.models.schemas import ProviderQuota, QuotaLimit, StreamModelOption
    from claude_hub.services import cross_review_settings, cross_reviewer
    from claude_hub.services.agent_stream import native

    monkeypatch.setattr(cross_review_settings, "resolve_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda p: p == AgentType.CLAUDE,
    )

    async def probe(
        _env: dict[str, str],
    ) -> tuple[str, list[StreamModelOption], str | None]:
        return (
            "http://127.0.0.1:11004",
            [StreamModelOption(id="gemini-4-argon_reasoning_high", label="Argon")],
            "gemini-4-argon_reasoning_high",
        )

    quotas = {
        "maso": ProviderQuota(
            provider="maso",
            available=True,
            state="near",
            enforcing=True,
            limits=[
                QuotaLimit(
                    scope="ep-argon",
                    label="gemini-4-argon",
                    state="near",
                    remaining_percent=8,
                )
            ],
        ),
        "claude": ProviderQuota(
            provider="claude",
            available=True,
            state="within",
            enforcing=True,
            limits=[
                QuotaLimit(
                    scope="weekly",
                    label="Claude",
                    state="within",
                    remaining_percent=80,
                )
            ],
        ),
    }

    # Worker: Codex/GPT. MASO Gemini has 8% (<15% reserve), installed Claude has 80%.
    # Healthy heterogeneous Claude MUST win over below-reserve MASO Gemini!
    target = await cross_reviewer.resolve_cross_reviewer_target(
        AgentType.CODEX,
        {},
        maso_probe=probe,
        quota_by_provider=quotas,
    )
    assert target is not None
    assert target.agent_type == AgentType.CLAUDE

    # Unpinned Cursor `{}` or `{CURSOR_MODEL: 'auto'}` cannot pretend to be heterogeneous as a reviewer
    assert not cross_reviewer.is_heterogeneous_reviewer(
        AgentType.CLAUDE,
        {},
        AgentType.CURSOR,
        {},
    )
    assert not cross_reviewer.is_heterogeneous_reviewer(
        AgentType.CODEX,
        {"CODEX_MODEL": "gpt-5.4"},
        AgentType.CURSOR,
        {"CURSOR_MODEL": "auto"},
    )
    assert not cross_reviewer.are_candidates_distinct_families(
        cross_reviewer.CrossReviewCandidate("cursor", model="auto"),
        cross_reviewer.CrossReviewCandidate("codex", model="gpt-5.4"),
    )
    # Unknown/dynamic worker families ALSO fail closed (Cursor `{}` or `CURSOR_MODEL=auto` worker -> Claude reviewer)
    assert not cross_reviewer.is_heterogeneous_reviewer(
        AgentType.CURSOR,
        {},
        AgentType.CLAUDE,
        {},
    )
    assert not cross_reviewer.is_heterogeneous_reviewer(
        AgentType.CURSOR,
        {"CURSOR_MODEL": "auto"},
        AgentType.CLAUDE,
        {"ANTHROPIC_MODEL": "claude-opus-4-6"},
    )
    assert (
        cross_reviewer.select_cross_reviewer_candidates(
            AgentType.CURSOR,
            {"CURSOR_MODEL": "auto"},
            maso_base_url="http://127.0.0.1:11004",
            maso_models=[StreamModelOption(id="gemini-4-argon_reasoning_high", label="Argon")],
            allow_same_model_fallback=False,
        )
        == []
    )
    # Distinct concrete model codes (argon vs neon vs carbon) are heterogeneous and distinct,
    # whereas same normalized base code across providers (maso argon_reasoning_high vs cursor argon-high) is not.
    assert (
        cross_reviewer.canonical_model_family("gemini-4-argon_reasoning_high") == "gemini-4-argon"
    )
    assert cross_reviewer.canonical_model_family("gemini-4-neon-xhigh") == "gemini-4-neon"
    assert cross_reviewer.canonical_model_family("gemini-4-carbon-high") == "gemini-4-carbon"
    assert not cross_reviewer.are_candidates_distinct_families(
        cross_reviewer.CrossReviewCandidate("maso", model="gemini-4-argon_reasoning_high"),
        cross_reviewer.CrossReviewCandidate("cursor", model="gemini-4-argon-high"),
    )
    assert cross_reviewer.are_candidates_distinct_families(
        cross_reviewer.CrossReviewCandidate("maso", model="gemini-4-argon_reasoning_high"),
        cross_reviewer.CrossReviewCandidate("cursor", model="gemini-4-neon-xhigh"),
    )
    assert cross_reviewer.are_candidates_distinct_families(
        cross_reviewer.CrossReviewCandidate("maso", model="gemini-4-argon_reasoning_high"),
        cross_reviewer.CrossReviewCandidate("cursor", model="gemini-4-carbon-high"),
    )
    assert cross_reviewer.are_candidates_distinct_families(
        cross_reviewer.CrossReviewCandidate("maso", model="gemini-4-argon_reasoning_high"),
        cross_reviewer.CrossReviewCandidate("maso", model="gemini-4-carbon_reasoning_high"),
    )


def test_legacy_interrupted_delivery_recovery_and_out_of_order_completion_ack(
    tmp_path: Path,
) -> None:
    """Astra P1 #3 & P2 #4: legacy tentative-read sent_turns reopen on recovery, and fast completion before mark_delivered still ACKs."""
    import json

    dot_home = tmp_path / "dot_legacy"
    dot_home.mkdir(parents=True)
    (dot_home / "inbox.json").write_text(
        json.dumps(
            [
                {
                    "id": "ev-legacy-1",
                    "at": "2026-11-28T09:00:00Z",
                    "kind": "task_ready",
                    "text": "Legacy interrupted wake item",
                    "key": "task_ready:legacy-1",
                    "read": True,
                }
            ]
        ),
        encoding="utf-8",
    )
    (dot_home / "state.json").write_text(
        json.dumps(
            {
                "tab_id": "tab-legacy",
                "sent_turns": [
                    {
                        "at": "2026-11-28T09:01:00+00:00",
                        "hub": True,
                        "acked": True,
                        "ids": ["ev-legacy-1"],
                        "delivery_id": "deliv-legacy-1",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    dot = DotService(DotStore(dot_home))
    dot.store.ensure()
    # Before recovery, migrated explicit-read event appears read
    assert dot.store.list_inbox(unread_only=True) == []
    # Recovery recognizes legacy entry lacking `db_tentative_read` and reopens event to unread!
    assert dot.recover_interrupted_deliveries() == 1
    assert [e["id"] for e in dot.store.list_inbox(unread_only=True)] == ["ev-legacy-1"]

    # Out-of-order completion race: `_turn_ended(finished=True)` arriving BEFORE `mark_delivered()`
    # still marks the wake event read so it is not re-delivered on the next wake.
    plan = dot.prepare_turn(
        "Handle pending hub events.",
        "conv-race-1",
        turn_metadata={"event_wake": True, "system_turn_kind": "wake"},
    )
    assert plan.delivered_event_ids == ["ev-legacy-1"]
    dot._turn_ended(None, None, "2099-01-01T00:05:00Z", failed=False, cancelled=False)
    dot.mark_delivered(plan.delivery_id)
    assert dot.store.list_inbox(unread_only=True) == []
