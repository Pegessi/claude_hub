"""Unit and integration tests for Unified Attention, Feedback/Tidy isolation, Evo Topic Snapshot, and Sleep Evolution Feishu callbacks."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import json
import secrets
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock

import httpx
import pytest
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from fastapi import APIRouter, FastAPI

from claude_hub.api import feishu_bot as bot_api
from claude_hub.api.routes.feishu_bot import card_actions
from claude_hub.models import (
    AgentType,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    ScheduledTask,
    ScheduledTaskKind,
    SessionKind,
    TerminalTab,
    Workspace,
    WorkspaceSessionRole,
    WorkspaceTask,
    WorkspaceTaskMode,
    WorkspaceTaskStatus,
)
from claude_hub.services.agent_stream.native import ClaudeNativeSession
from claude_hub.services.agent_stream.store import ReplyExcerpt, StreamSummary
from claude_hub.services.chat_message_inbox import ChatMessageInbox, InboxEvidence, InboxTarget
from claude_hub.services.dot import DotService, DotStore, reset_dot_service
from claude_hub.services.dot.context import TURN_PACK_CHARS, TURN_PACK_MAX_BYTES, build_turn_pack
from claude_hub.services.dot.prompts import MORNING_PATROL_MESSAGE, TIDY_MESSAGE
from claude_hub.services.dot.runtime.obligations import (
    apply_morning_patrol_scan,
    build_unified_attention_snapshot,
    collect_pending_obligations,
)
from claude_hub.services.evo_topic import (
    EVO_TOPIC_SNAPSHOT_MARKER,
    fetch_evo_topic_snapshot,
    list_active_topics,
)
from claude_hub.services.feedback_automation import FeedbackAutomationSettings
from claude_hub.services.feedback_lessons import FeedbackLessonStore
from claude_hub.services.feishu_bot import FeishuBotConfig
from claude_hub.services.feishu_bot_pool import FeishuBotPoolStore, OwnerIdentity
from claude_hub.services.sleep_evolution import (
    SleepEvolutionCommandResult,
    SleepEvolutionCoordinator,
    build_sleep_evolution_digest_card,
    build_sleep_evolution_digest_card_by_id,
    default_sleep_evolution_runner,
    format_sleep_evolution_diff_reply,
    resolve_sleep_evolution_script,
)
from claude_hub.services.task_lifecycle import LifecycleFacts, derive_task_lifecycle
from claude_hub.services.workspace_manager import WorkspaceManager

wm_mod = importlib.import_module("claude_hub.services.workspace_manager")


def _make_tab(
    tab_id: str,
    name: str,
    *,
    cwd: str = "/tmp/project",
    created_at: datetime,
    last_viewed_at: Optional[datetime] = None,
    archived: bool = False,
    session_kind: SessionKind = SessionKind.CHAT,
    workspace_id: Optional[str] = None,
    workspace_name: Optional[str] = None,
    display_workspace_id: Optional[str] = None,
    display_workspace_name: Optional[str] = None,
    workspace_role: Optional[WorkspaceSessionRole] = None,
    managed_session_id: Optional[str] = None,
    subagent_id: Optional[str] = None,
    parent_tab_id: Optional[str] = None,
) -> TerminalTab:
    return TerminalTab(
        id=tab_id,
        name=name,
        cwd=cwd,
        port=0,
        created_at=created_at,
        last_viewed_at=last_viewed_at,
        is_active=not archived,
        archived=archived,
        session_kind=session_kind,
        workspace_id=workspace_id,
        workspace_name=workspace_name,
        display_workspace_id=display_workspace_id,
        display_workspace_name=display_workspace_name,
        workspace_role=workspace_role,
        managed_session_id=managed_session_id,
        subagent_id=subagent_id,
        parent_tab_id=parent_tab_id,
    )


def _write_fake_evo_topic(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


# ── Module 1: Unified Attention Graph & Action-level Backoff ──────────────────


def test_unified_attention_snapshot_fuses_signals_filters_noise_and_masks_secrets(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 21, 10, 30, tzinfo=timezone.utc)  # Monday
    store = DotStore(tmp_path / "dot")
    store.ensure()
    store.update_state(tab_id="tab-dot-self")

    # Fake evo_topic.py returning active topic with dirty branch and a secret token
    script = _write_fake_evo_topic(
        tmp_path / "evo_workspace" / "tools" / "evo_topic.py",
        (
            "import json, sys\n"
            "if 'list-active' in sys.argv:\n"
            "    print(json.dumps({'topics': [\n"
            "        {'id': 'kv-cache-v2', 'title': 'KVCache rollout sk-secret1234567890abcd',\n"
            "         'dirty_branches': ['xperf_evo:feat/kv-v2'],\n"
            "         'summary': 'Verify P99 latency with Bearer supersecrettoken12345'}\n"
            "    ]}))\n"
        ),
    )

    ws_evo = Workspace(
        id="ws-evo",
        name="evo_workspace",
        path=str(tmp_path / "evo_workspace"),
        default_branch="main",
        session_prefix="evo",
        created_at=now,
        updated_at=now,
    )
    ws_hub = Workspace(
        id="ws-hub",
        name="claude_hub",
        path=str(tmp_path / "claude_hub"),
        default_branch="main",
        session_prefix="hub",
        created_at=now,
        updated_at=now,
    )

    # Tasks: 1 awaiting_acceptance, 1 zombie todo (must be filtered), 1 system_internal (filtered)
    t_accept = WorkspaceTask(
        id="t-accept",
        workspace_id="ws-hub",
        title="Approve attention graph Bearer secretvalue987654321",
        prompt="Implement",
        agent_type=AgentType.CODEX,
        status=WorkspaceTaskStatus.REVIEW,
        review_cycle=1,
        reviewed_cycle=1,
        review_completed_at=now,
        human_acceptance_requested_at=now,
        created_at=now,
        updated_at=now,
    )
    t_zombie_todo = WorkspaceTask(
        id="t-zombie-todo",
        workspace_id="ws-hub",
        title="Zombie todo never started",
        prompt="Stale",
        agent_type=AgentType.CODEX,
        status=WorkspaceTaskStatus.TODO,
        created_at=now - timedelta(days=30),
        updated_at=now - timedelta(days=30),
    )
    t_internal = WorkspaceTask(
        id="t-internal",
        workspace_id="ws-hub",
        title="Internal job",
        prompt="Internal",
        agent_type=AgentType.CODEX,
        system_internal=True,
        status=WorkspaceTaskStatus.FAILED,
        failed_at=now,
        created_at=now,
        updated_at=now,
    )
    tasks = {t.id: t for t in (t_accept, t_zombie_todo, t_internal)}
    fake_wm = SimpleNamespace(
        workspaces={"ws-evo": ws_evo, "ws-hub": ws_hub},
        tasks=tasks,
        sessions={},
        task_lifecycles=lambda ts: {
            t.id: derive_task_lifecycle(LifecycleFacts(task=t, now=now)) for t in ts
        },
        find_workspace_for_local_path=lambda p: (
            ws_evo if "evo_workspace" in p else (ws_hub if "claude_hub" in p else None)
        ),
    )

    tabs = [
        # Hot manual mainline chats (within 48h)
        _make_tab(
            "tab-hot-1",
            "KVCache perf debug sk-1234567890abcdef",
            cwd=str(tmp_path / "evo_workspace"),
            created_at=now - timedelta(hours=10),
        ),
        _make_tab(
            "tab-hot-2",
            "Hub attention design",
            cwd=str(tmp_path / "claude_hub"),
            created_at=now - timedelta(hours=2),
        ),
        # Stale (>48h) -> filtered out
        _make_tab(
            "tab-stale",
            "Old investigation",
            cwd=str(tmp_path / "claude_hub"),
            created_at=now - timedelta(hours=72),
        ),
        # Dot itself -> filtered out
        _make_tab(
            "tab-dot-self",
            "Ted",
            cwd=str(tmp_path / "dot"),
            created_at=now - timedelta(minutes=5),
        ),
        # Archived -> filtered out
        _make_tab(
            "tab-archived",
            "Archived chat",
            cwd=str(tmp_path / "claude_hub"),
            created_at=now - timedelta(hours=1),
            archived=True,
        ),
        # Subagent -> filtered out
        _make_tab(
            "tab-sub",
            "Subagent lookup",
            cwd=str(tmp_path / "claude_hub"),
            created_at=now - timedelta(hours=1),
            subagent_id="sub-1",
        ),
        # Managed background role -> filtered out
        _make_tab(
            "tab-worker",
            "Worker session",
            cwd=str(tmp_path / "claude_hub"),
            created_at=now - timedelta(hours=1),
            workspace_role=WorkspaceSessionRole.WORKER,
            managed_session_id="sess-1",
        ),
        # Completed Feishu triage -> filtered out
        _make_tab(
            "tab-feishu-triage",
            "Feishu /ai: check alert",
            cwd=str(tmp_path / "claude_hub"),
            created_at=now - timedelta(hours=1),
        ),
    ]
    fake_tm = SimpleNamespace(list_tabs=lambda: tabs)
    summaries = {
        "tab-hot-1": StreamSummary(
            excerpt=ReplyExcerpt(
                text="Found bottleneck using ghp_1234567890abcdefghij1234567890",
                written_at=now - timedelta(minutes=30),
                mtime_ns=1,
                size=10,
            ),
            last_activity_at=now - timedelta(minutes=30),
        ),
        "tab-hot-2": StreamSummary(
            excerpt=ReplyExcerpt(
                text="Unified snapshot spec finalized",
                written_at=now - timedelta(minutes=10),
                mtime_ns=1,
                size=10,
            ),
            last_activity_at=now - timedelta(minutes=10),
        ),
        "tab-stale": StreamSummary(
            excerpt=None,
            last_activity_at=now - timedelta(hours=60),
        ),
        "tab-feishu-triage": StreamSummary(
            excerpt=ReplyExcerpt(
                text="Alert checked and resolved.",
                written_at=now - timedelta(minutes=20),
                mtime_ns=1,
                size=10,
            ),
            last_activity_at=now - timedelta(minutes=20),
        ),
    }

    snap = build_unified_attention_snapshot(
        store,
        fake_wm,
        fake_tm,
        now=now,
        evo_topic_script=script,
        feishu_triage_tab_ids=set(),
        stream_summaries=summaries,
    )

    assert snap["active_chat_count"] == 2
    projects = {g["project"]: g["chats"] for g in snap["active_chats_by_project"]}
    assert set(projects.keys()) == {"evo_workspace", "claude_hub"}
    assert [c["tab_id"] for c in projects["evo_workspace"]] == ["tab-hot-1"]
    assert [c["tab_id"] for c in projects["claude_hub"]] == ["tab-hot-2"]
    assert [t["task_id"] for t in snap["awaiting_acceptance"]] == ["t-accept"]
    assert snap["needs_input"] == []
    assert snap["failed"] == []
    assert len(snap["active_topics"]) == 1
    assert snap["active_topics"][0]["dirty_branches"] == ["xperf_evo:feat/kv-v2"]

    # Secrets must be masked everywhere (snapshot + rendered TurnPack)
    dumped = json.dumps(snap, ensure_ascii=False)
    for raw_secret in (
        "sk-1234567890abcdef",
        "sk-secret1234567890abcd",
        "ghp_1234567890abcdefghij1234567890",
        "supersecrettoken12345",
        "secretvalue987654321",
    ):
        assert raw_secret not in dumped
    assert "[REDACTED]" in dumped

    # Pack assembly must respect TURN_PACK_MAX_BYTES and include masked attention
    pack = build_turn_pack(
        store,
        None,
        "早报盘点",
        first_turn=True,
        session_turn=1,
        now=now,
        wake=True,
        obligations=snap,
        attention=snap,
    )
    assert len(pack.text) <= TURN_PACK_CHARS
    assert len(pack.text.encode("utf-8")) <= TURN_PACK_MAX_BYTES
    assert "## Unified attention" in pack.text
    assert "xperf_evo:feat/kv-v2" in pack.text
    assert "sk-1234567890abcdef" not in pack.text
    assert "ghp_1234567890abcdefghij1234567890" not in pack.text


def test_action_level_remind_count_parks_independently_and_lists_once_on_friday(
    tmp_path: Path,
) -> None:
    store = DotStore(tmp_path / "dot")
    store.ensure()
    fake_wm = SimpleNamespace(workspaces={}, tasks={}, sessions={})
    fake_tm = SimpleNamespace(list_tabs=lambda: [])

    focus = store.add_focus(
        "Ship Attention Graph",
        priority=1,
        waiting_on="user",
        steps=[
            {"label": "Approve schema A", "status": "active"},
            {"label": "Approve rollout B", "status": "active"},
        ],
    )
    fid = focus["id"]

    mon = datetime(2026, 12, 21, 10, 30, tzinfo=timezone.utc)  # Monday
    tue = datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)  # Tuesday
    wed = datetime(2026, 12, 23, 10, 30, tzinfo=timezone.utc)  # Wednesday
    fri = datetime(2026, 12, 25, 10, 30, tzinfo=timezone.utc)  # Friday

    # Day 1 (Mon): both steps are reminded (count 0 -> 1)
    r1 = apply_morning_patrol_scan(
        store,
        fake_wm,
        tm=fake_tm,
        stamp="2026-12-21",
        advance_reminders=True,
        now=mon,
        include_topics=False,
    )
    assert len(r1["focus_waiting_on_user"]) == 2
    step_a_key = next(
        x["action_key"]
        for x in r1["focus_waiting_on_user"]
        if x["action_label"] == "Approve schema A"
    )
    step_b_key = next(
        x["action_key"]
        for x in r1["focus_waiting_on_user"]
        if x["action_label"] == "Approve rollout B"
    )

    # User interacts with step B ONLY -> step B resets to 0; step A remains at 1
    store.acknowledge_action_reminder(step_b_key)

    # Day 2 (Tue): step A goes 1 -> 2 (auto-parked!), step B goes 0 -> 1 (still active!)
    r2 = apply_morning_patrol_scan(
        store,
        fake_wm,
        tm=fake_tm,
        stamp="2026-12-22",
        advance_reminders=True,
        now=tue,
        include_topics=False,
    )
    assert len(r2["focus_waiting_on_user"]) == 2
    assert store.get_action_reminder(step_a_key)["status"] == "parked"  # type: ignore[index]
    assert store.get_action_reminder(step_a_key)["remind_count"] == 2  # type: ignore[index]
    assert store.get_action_reminder(step_b_key)["status"] == "active"  # type: ignore[index]
    assert store.get_action_reminder(step_b_key)["remind_count"] == 1  # type: ignore[index]

    # Day 3 (Wed): step A is MUTED from daily morning patrol; step B is still surfaced (1 -> 2 -> parked)
    r3 = apply_morning_patrol_scan(
        store,
        fake_wm,
        tm=fake_tm,
        stamp="2026-12-23",
        advance_reminders=True,
        now=wed,
        include_topics=False,
    )
    assert [x["action_label"] for x in r3["focus_waiting_on_user"]] == ["Approve rollout B"]
    assert [x["action_key"] for x in r3["parked_actions"]] == [step_a_key]
    assert r3["friday_parked_review"] == []

    # Day 4 (Thu): BOTH step A and step B are parked -> daily patrol is completely muted
    thu = datetime(2026, 12, 24, 10, 30, tzinfo=timezone.utc)
    r4 = collect_pending_obligations(store, fake_wm, now=thu)
    assert r4["focus_waiting_on_user"] == []
    assert r4["total"] == 0
    assert len(r4["parked_actions"]) == 2
    assert r4["friday_parked_review"] == []

    # Day 5 (Fri): Friday weekly cleanup surfaces both parked actions ONCE asking keep/drop
    r5 = apply_morning_patrol_scan(
        store,
        fake_wm,
        tm=fake_tm,
        stamp="2026-12-25",
        advance_reminders=True,
        now=fri,
        include_topics=False,
    )
    assert r5["is_friday_cleanup"] is True
    assert len(r5["friday_parked_review"]) == 2

    # Second patrol run later the same Friday does NOT re-list them
    r5_again = collect_pending_obligations(store, fake_wm, now=fri)
    assert r5_again["friday_parked_review"] == []

    # User updating Focus item resets action-level backoff
    store.update_focus(fid, title="Ship Attention Graph v2")
    after_edit = collect_pending_obligations(store, fake_wm, now=thu)
    assert len(after_edit["focus_waiting_on_user"]) == 2


def test_evo_topic_list_active_timeout_and_missing_fail_silent(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.py"
    assert list_active_topics(script_path=missing) == []

    slow_script = _write_fake_evo_topic(
        tmp_path / "slow_evo_topic.py",
        "import time; time.sleep(5)\n",
    )
    started = time.monotonic()
    assert list_active_topics(script_path=slow_script, timeout_seconds=0.15) == []
    assert time.monotonic() - started < 1.0


# ── Module 2: Feedback Foreground Decoupling & Dot Tidy Isolation ─────────────


@pytest.mark.asyncio
async def test_feedback_automation_not_starved_by_foreground_chat_and_caps_batch_and_reentrancy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 21, 12, 0)
    manager = object.__new__(WorkspaceManager)
    manager.workspaces = {
        "ws": Workspace(
            id="ws",
            name="Test",
            path=str(tmp_path),
            default_branch="main",
            session_prefix="test",
            created_at=now,
            updated_at=now,
        )
    }
    manager.tasks = {}
    manager.sessions = {
        "busy-worker": ManagedSession(
            id="busy-worker",
            workspace_id="ws",
            tab_id="tab-worker",
            role=WorkspaceSessionRole.WORKER,
            agent_type=AgentType.CLAUDE,
            status=ManagedSessionStatus.WORKING,
            title="Busy Worker",
            workspace_path=str(tmp_path),
            tmux_session="worker",
            created_at=now,
            updated_at=now,
        )
    }
    manager._feedback_summary_locks = {}
    manager._feedback_chat_busy = lambda: True  # Foreground Chat actively streaming!
    monkeypatch.setattr(manager, "_feedback_store", lambda: FeedbackLessonStore(tmp_path))
    monkeypatch.setattr(
        manager, "_workspace_task_records_dir", lambda wid: tmp_path / wid / "task_records"
    )
    monkeypatch.setattr(wm_mod, "_now", lambda: now)

    # Configure max_records=10 (above the auto incremental cap of 5)
    manager.configure_feedback_automation(
        "ws", FeedbackAutomationSettings(enabled=True, max_records=10)
    )
    rec_dir = tmp_path / "ws" / "task_records"
    rec_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(9):
        ts = (now + timedelta(seconds=idx + 1)).isoformat()
        (rec_dir / f"{ts}-t{idx}.json").write_text(
            json.dumps(
                {
                    "workspace_id": "ws",
                    "archived_at": ts,
                    "task": {"id": f"t{idx}", "title": f"Task {idx}", "status": "done"},
                    "reports": [{"id": "r1", "state": "review_failed", "message": "fix"}],
                }
            ),
            encoding="utf-8",
        )

    dispatch = AsyncMock(return_value=SimpleNamespace(id="run-1", running=True, task_id=None))
    monkeypatch.setattr(manager, "_summarize_workspace_feedback_locked", dispatch)

    # Must NOT starve despite _feedback_chat_busy()==True and busy foreground worker!
    await manager._tick_feedback_automation()
    assert dispatch.await_count == 1
    selected = dispatch.call_args.kwargs["summary_input"]
    # Batch size strictly capped at 5 per incremental tick
    assert len(selected["input_records"]) == 5

    # Reentrancy guard: while a silent reaper job is active, next tick must NOT dispatch again
    gate = asyncio.Event()
    active_job = asyncio.create_task(gate.wait())
    manager._feedback_reaper_jobs = {"ws": active_job}  # type: ignore[assignment]
    monkeypatch.setattr(wm_mod, "_now", lambda: now + timedelta(hours=2))
    await manager._tick_feedback_automation()
    assert dispatch.await_count == 1
    gate.set()
    await active_job


@pytest.mark.asyncio
async def test_dot_tidy_runs_in_isolated_background_worker_without_touching_resident_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = DotStore(tmp_path / "dot")
    store.ensure()
    store.update_state(
        tab_id="tab-ted-resident",
        tidy_schedule_id="sched-dot-tidy",
        session_conversation_id="conv-ted-warm-kv",
        session_turns=7,
        turn_pack_snapshot={"version": 1, "session_turn": 7, "sections": {}},
    )
    dot = DotService(store)
    received_prompts: list[str] = []
    tidy_started = asyncio.Event()
    tidy_release = asyncio.Event()

    async def fake_tidy_caller(prompt: str) -> str:
        received_prompts.append(prompt)
        tidy_started.set()
        await tidy_release.wait()
        return "[quiet]"

    setattr(dot, "_tidy_model_caller", fake_tidy_caller)

    now = datetime(2026, 12, 21, 3, 17, 0)
    manager = object.__new__(WorkspaceManager)
    manager._sched_fire_locks = {}
    manager.scheduled_task_runs = {}
    tidy_task = ScheduledTask(
        id="sched-dot-tidy",
        name="Dot nightly tidy",
        kind=ScheduledTaskKind.CHAT_TURN,
        tab_id="tab-ted-resident",
        agent_type=AgentType.CLAUDE,
        cron="17 3 * * *",
        message=TIDY_MESSAGE,
        enabled=True,
        next_run_at=now,
        created_at=now,
        updated_at=now,
    )
    manager.scheduled_tasks = {tidy_task.id: tidy_task}
    monkeypatch.setattr(manager, "_save_scheduled_tasks", lambda: None)
    monkeypatch.setattr(manager, "_runtime_now", lambda: now)
    monkeypatch.setattr(
        manager,
        "_compute_next_run",
        lambda task, cur: cur + timedelta(days=1),
    )
    queue_spy = AsyncMock(side_effect=AssertionError("tidy must NEVER queue into resident Dot tab"))
    monkeypatch.setattr(manager, "_drain_scheduled_chat_runs", queue_spy)

    reset_dot_service(dot)
    try:
        from claude_hub.services import ttyd_manager

        monkeypatch.setattr(ttyd_manager, "get_tab", lambda tid: SimpleNamespace(id=tid))
        # Must return immediately (non-blocking) so the 60s monitor loop never stalls or cancels tidy!
        t0 = time.monotonic()
        run = await manager._fire_scheduled_task(tidy_task, now)
        assert time.monotonic() - t0 < 1.0
        assert tidy_task.last_status == "running"
        await asyncio.wait_for(tidy_started.wait(), timeout=2.0)
        tidy_release.set()
        bg_task = getattr(dot, "_tidy_task", None)
        assert bg_task is not None
        await bg_task
    finally:
        reset_dot_service(None)

    assert run is None
    assert manager.scheduled_task_runs == {}
    queue_spy.assert_not_awaited()
    assert len(received_prompts) == 1
    assert "isolated, one-shot background tidy worker" in received_prompts[0]
    assert tidy_task.last_status == "ok"

    # Resident Dot chat conversation state and KV-Cache snapshot remain 100% untouched!
    state = store.read_state()
    assert state["session_conversation_id"] == "conv-ted-warm-kv"
    assert state["session_turns"] == 7
    assert state.get("rotate_requested") is None
    assert state["turn_pack_snapshot"] == {"version": 1, "session_turn": 7, "sections": {}}
    assert state.get("last_tidy_at") is not None


# ── Module 3: evo_workspace Topic Snapshot First-Turn Auto-Injection ──────────


@pytest.mark.asyncio
async def test_evo_topic_snapshot_injects_once_on_turn1_and_task_assignment_without_breaking_kv_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evo_root = tmp_path / "evo_workspace"
    sub_repo = evo_root / "repos" / "xperf_evo"
    sub_repo.mkdir(parents=True)
    # Initialize real git repo + linked worktree outside evo_root to verify worktree matching
    subprocess.run(["git", "init", "-q", str(sub_repo)], check=True)
    subprocess.run(
        ["git", "-C", str(sub_repo), "config", "user.email", "t@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(sub_repo), "config", "user.name", "Test"], check=True)
    (sub_repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(sub_repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(sub_repo), "commit", "-q", "-m", "init"], check=True)
    wt_dir = tmp_path / "xperf_evo_wt"
    subprocess.run(
        ["git", "-C", str(sub_repo), "worktree", "add", "-q", "-b", "feat/topic-test", str(wt_dir)],
        check=True,
    )

    call_log = tmp_path / "evo_topic_calls.txt"
    script = _write_fake_evo_topic(
        evo_root / "tools" / "evo_topic.py",
        (
            "import json, pathlib, sys\n"
            f"pathlib.Path({str(call_log)!r}).open('a').write(' '.join(sys.argv[1:]) + '\\n')\n"
            "if 'snapshot' in sys.argv:\n"
            "    cwd = sys.argv[sys.argv.index('--cwd') + 1]\n"
            "    if 'miss' in cwd:\n"
            "        print(json.dumps({'matched': False, 'markdown': ''}))\n"
            "    else:\n"
            "        print(json.dumps({'matched': True, 'markdown': '## Topic: FP8 KVCache\\nToken: sk-1234567890abcdef'}))\n"
        ),
    )
    monkeypatch.setenv("CLAUDE_HUB_EVO_WORKSPACE_ROOT", str(evo_root))
    monkeypatch.setenv("CLAUDE_HUB_EVO_TOPIC_SCRIPT", str(script))

    # 1. Direct hit via linked worktree of evo_workspace sub-repo + secret masking
    snap = fetch_evo_topic_snapshot(wt_dir)
    assert EVO_TOPIC_SNAPSHOT_MARKER in snap
    assert "FP8 KVCache" in snap
    assert "sk-1234567890abcdef" not in snap
    assert "[REDACTED]" in snap

    # 2. Unrelated repo outside evo_workspace -> silent skip without invoking script
    other_dir = tmp_path / "unrelated_repo"
    other_dir.mkdir()
    calls_before = call_log.read_text(encoding="utf-8").splitlines()
    assert fetch_evo_topic_snapshot(other_dir) == ""
    assert call_log.read_text(encoding="utf-8").splitlines() == calls_before

    # 3. Matched=false inside evo_workspace -> returns empty cleanly
    miss_dir = evo_root / "miss_topic"
    miss_dir.mkdir()
    assert fetch_evo_topic_snapshot(miss_dir) == ""

    # 4. Timeout (>1.5s) -> silent empty fallback
    slow = _write_fake_evo_topic(tmp_path / "slow_snap.py", "import time; time.sleep(5)\n")
    t0 = time.monotonic()
    assert fetch_evo_topic_snapshot(evo_root, script_path=slow, timeout_seconds=0.15) == ""
    assert time.monotonic() - t0 < 1.0

    # 5. SessionCore Turn 1 injects topic snapshot ONCE; Turn 2+ never calls script or mutates system prompt!
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    sess = ManagedSession(
        id="sess-evo",
        workspace_id="ws-evo",
        tab_id="tab-evo",
        role=WorkspaceSessionRole.ORCHESTRATOR,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.IDLE,
        title="Evo Chat",
        workspace_path=str(wt_dir),
        tmux_session="evo",
        created_at=now,
        updated_at=now,
    )
    provider = ClaudeNativeSession(sess)
    provider._dot_system_pack = "FIXED_SYSTEM_PREFIX"

    calls_before_t1 = len(call_log.read_text(encoding="utf-8").splitlines())
    prompt_t1, _ = await provider._with_first_turn_prefixes("Investigate FP8 kernel")
    assert EVO_TOPIC_SNAPSHOT_MARKER in prompt_t1
    assert "FP8 KVCache" in prompt_t1
    assert "sk-1234567890abcdef" not in prompt_t1
    assert provider._dot_system_pack == "FIXED_SYSTEM_PREFIX"
    calls_after_t1 = len(call_log.read_text(encoding="utf-8").splitlines())
    assert calls_after_t1 == calls_before_t1 + 1

    # Turn 2: zero re-injection, zero subprocess invocation, fixed system prompt unchanged!
    prompt_t2, _ = await provider._with_first_turn_prefixes("Next follow-up question")
    assert EVO_TOPIC_SNAPSHOT_MARKER not in prompt_t2
    assert prompt_t2 == "Next follow-up question"
    assert provider._dot_system_pack == "FIXED_SYSTEM_PREFIX"
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == calls_after_t1

    # 6. Task assignment prompt (both reviewed & subagent modes) includes topic snapshot once
    wm = object.__new__(WorkspaceManager)
    ws = Workspace(
        id="ws-evo",
        name="evo_workspace",
        path=str(evo_root),
        member_paths=[str(sub_repo)],
        default_branch="main",
        session_prefix="evo",
        created_at=now,
        updated_at=now,
    )
    wm.workspaces = {"ws-evo": ws}
    wm.tasks = {}
    wm.sessions = {sess.id: sess}
    wm.reports = {}
    monkeypatch.setattr(wm, "_feedback_store", lambda: FeedbackLessonStore(tmp_path / "fb"))
    task = WorkspaceTask(
        id="task-evo-1",
        workspace_id="ws-evo",
        title="Fix FP8 KVCache",
        prompt="Profile and fix",
        agent_type=AgentType.CODEX,
        status=WorkspaceTaskStatus.TODO,
        task_mode=WorkspaceTaskMode.REVIEWED,
        worktree_path=str(wt_dir),
        created_at=now,
        updated_at=now,
    )
    assignment = wm._build_task_assignment_prompt(ws, task, sess, lesson_context=[])
    assert EVO_TOPIC_SNAPSHOT_MARKER in assignment
    assert "FP8 KVCache" in assignment
    assert "sk-1234567890abcdef" not in assignment

    # Subagent mode task assignment also receives the topic snapshot
    sub_task = task.model_copy(
        update={"id": "task-evo-sub", "task_mode": WorkspaceTaskMode.SUBAGENT}
    )
    sub_assignment = wm._build_task_assignment_prompt(ws, sub_task, sess, lesson_context=[])
    assert EVO_TOPIC_SNAPSHOT_MARKER in sub_assignment
    assert "FP8 KVCache" in sub_assignment

    # Passing that assignment prompt into a fresh Turn-1 session must NOT double-inject
    provider2 = ClaudeNativeSession(sess)
    wrapped_assignment, _ = await provider2._with_first_turn_prefixes(assignment)
    assert wrapped_assignment.count(EVO_TOPIC_SNAPSHOT_MARKER) == 1


# ── Module 4: Sleep Evolution Feishu Interactive Card & Callback Loop ─────────


def _setup_feishu_callback_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    token = "sleep-verify-token"
    key = "sleep-encrypt-key"
    pool = FeishuBotPoolStore(tmp_path / "pool.json", tmp_path / "legacy.json")
    bot_id = pool.create_bot(
        name="SleepBot", config=FeishuBotConfig("app-sleep", "secret-sleep"), environ={}
    )
    current = pool.effective(bot_id, {})
    pool.configure_callbacks(
        bot_id,
        callback_enabled=True,
        expected_revision=current.revision,
        verification_token=token,
        encrypt_key=key,
        expected_tenant_key="tenant-sleep",
        environ={},
    )
    owner = OwnerIdentity(open_id="local", email="local@localhost", kind="local")
    current = pool.effective(bot_id, {})
    code, _, _ = pool.issue_code(
        bot_id,
        owner=owner,
        tab_id="tab-dot",
        workspace_id=None,
        expected_revision=current.revision,
        environ={},
    )
    claim, word = pool.claim_code(
        bot_id, code=code, sender_open_id="ou-owner", chat_id="oc-p2p", environ={}
    )
    current = pool.effective(bot_id, {})
    pool.activate_claim(
        bot_id,
        pairing_id=claim.pairing_id,
        confirm_word=word,
        actor=owner,
        expected_revision=current.revision,
        environ={},
    )

    async def unused(*_: Any) -> Any:
        return InboxEvidence("absent")

    inbox = ChatMessageInbox(
        tmp_path / "inbox.json", lambda _: InboxTarget("incarnation"), unused, unused
    )
    monkeypatch.setattr(bot_api, "_pool", pool)
    monkeypatch.setattr(bot_api, "_binding_still_routes", lambda *_: True)
    monkeypatch.setattr(card_actions.answers, "inbox", lambda: inbox)
    card_actions._rates.clear()

    router = APIRouter(prefix="/api/feishu/bot")
    card_actions.register_card_routes(router)
    app = FastAPI()
    app.include_router(router)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://sandbox.invalid"
    )

    def sign(payload: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
        iv = b"sleep-iv-1234567"
        encrypted = AES.new(hashlib.sha256(key.encode()).digest(), AES.MODE_CBC, iv).encrypt(
            pad(json.dumps(payload).encode(), 16)
        )
        raw = json.dumps({"encrypt": base64.b64encode(iv + encrypted).decode()}).encode()
        stamp = str(int(time.time()))
        nonce = secrets.token_hex(12)
        sig = hashlib.sha256((stamp + nonce + key).encode() + raw).hexdigest()
        return raw, {
            "content-type": "application/json",
            "x-lark-request-timestamp": stamp,
            "x-lark-request-nonce": nonce,
            "x-lark-signature": sig,
        }

    def make_event(
        *,
        event_id: str,
        value: dict[str, Any],
        open_id: str = "ou-owner",
        chat_id: str = "oc-p2p",
    ) -> dict[str, Any]:
        return {
            "schema": "2.0",
            "header": {
                "event_id": event_id,
                "token": token,
                "create_time": str(int(time.time() * 1_000_000)),
                "event_type": "card.action.trigger",
                "app_id": "app-sleep",
                "tenant_key": "tenant-sleep",
            },
            "event": {
                "operator": {"open_id": open_id, "tenant_key": "tenant-sleep"},
                "host": "im_message",
                "context": {"open_message_id": "om-digest-card", "open_chat_id": chat_id},
                "action": {"tag": "button", "value": value},
            },
        }

    async def post(payload: dict[str, Any]) -> httpx.Response:
        raw, headers = sign(payload)
        return await client.post(
            f"/api/feishu/bot/bots/{bot_id}/card-actions", content=raw, headers=headers
        )

    return SimpleNamespace(
        bot_id=bot_id,
        inbox=inbox,
        make_event=make_event,
        post=post,
        client=client,
    )


def test_sleep_evolution_card_builder_and_script_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify script resolution order: share primary -> src fallback
    fake_home = tmp_path / "home"
    src_script = (
        fake_home / ".local" / "src" / "wzh-personal-skills" / "scripts" / "sleep_evolution.py"
    )
    share_script = (
        fake_home
        / ".local"
        / "share"
        / "wzh-personal-skills"
        / "main"
        / "scripts"
        / "sleep_evolution.py"
    )
    monkeypatch.delenv("CLAUDE_HUB_SLEEP_EVOLUTION_SCRIPT", raising=False)
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    assert resolve_sleep_evolution_script() is None
    src_script.parent.mkdir(parents=True)
    src_script.write_text("# src\n", encoding="utf-8")
    assert resolve_sleep_evolution_script() == src_script
    share_script.parent.mkdir(parents=True)
    share_script.write_text("# share\n", encoding="utf-8")
    assert resolve_sleep_evolution_script() == share_script

    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    digest_payload = {
        "digest_id": "digest-20261221",
        "summary": "夜间提炼 2 条候选技能改进",
        "items": [
            {
                "item_id": "item-1",
                "title": "Fix SSH retry quoting sk-1234567890abcdef",
                "target": "ssh-remote-dev/SKILL.md",
                "evidence_summary": "3 次远端命令因引号转义失败",
                "change_stats": {"files": 1, "insertions": 14, "deletions": 2},
                "status": "pending",
            },
            {
                "item_id": "item-2",
                "title": "Already accepted rule",
                "evidence_summary": "已合并历史记录",
                "change_stats": "+5 / -1",
                "status": "accepted",
            },
        ],
    }
    (digest_dir / "digest-20261221.json").write_text(
        json.dumps(digest_payload, ensure_ascii=False), encoding="utf-8"
    )

    card = build_sleep_evolution_digest_card_by_id("digest-20261221", digests_dir=digest_dir)
    assert card is not None and card.msg_type == "interactive"
    content = card.content
    assert content["schema"] == "2.0"
    assert content["config"]["update_multi"] is True  # type: ignore[index]
    dumped = json.dumps(content, ensure_ascii=False)
    assert "sk-1234567890abcdef" not in dumped
    assert "[REDACTED]" in dumped
    assert "3 次远端命令因引号转义失败" in dumped
    assert "+14 / -2" in dumped

    # Inspect the 3 callback buttons on pending item-1 vs decided item-2
    elements: list[dict[str, Any]] = content["body"]["elements"]  # type: ignore[index]
    col_sets = [el for el in elements if el.get("tag") == "column_set"]
    assert len(col_sets) == 2

    item1_buttons = [col["elements"][0] for col in col_sets[0]["columns"]]
    assert [b["text"]["content"] for b in item1_buttons] == ["合并生效", "看 diff", "驳回"]
    assert [b["disabled"] for b in item1_buttons] == [False, False, False]
    assert [b["behaviors"][0]["value"] for b in item1_buttons] == [
        {
            "kind": "sleep_evolution",
            "digest_id": "digest-20261221",
            "item_id": "item-1",
            "decision": "accept",
        },
        {
            "kind": "sleep_evolution",
            "digest_id": "digest-20261221",
            "item_id": "item-1",
            "decision": "diff",
        },
        {
            "kind": "sleep_evolution",
            "digest_id": "digest-20261221",
            "item_id": "item-1",
            "decision": "reject",
        },
    ]

    # Accepted item-2 has mutating buttons disabled while diff remains enabled
    item2_buttons = [col["elements"][0] for col in col_sets[1]["columns"]]
    assert [b["disabled"] for b in item2_buttons] == [True, False, True]


@pytest.mark.asyncio
async def test_sleep_evolution_feishu_three_buttons_concurrency_idempotency_and_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _setup_feishu_callback_harness(tmp_path, monkeypatch)
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    digest_file = digest_dir / "digest-20261221.json"
    digest_data = {
        "digest_id": "digest-20261221",
        "items": [
            {
                "item_id": "item-accept",
                "title": "Improve CUDA diagnostic skill",
                "evidence_summary": "Avoids missing nsys flags",
                "change_stats": {"files": 1, "insertions": 10, "deletions": 2},
                "status": "pending",
            },
            {
                "item_id": "item-reject",
                "title": "Noisy heuristic",
                "evidence_summary": "False positive warning",
                "change_stats": {"files": 1, "insertions": 3, "deletions": 0},
                "status": "pending",
            },
        ],
    }
    digest_file.write_text(json.dumps(digest_data), encoding="utf-8")

    fake_script = tmp_path / "sleep_evolution.py"
    fake_script.write_text("# stub\n", encoding="utf-8")

    run_calls: list[tuple[str, str, str]] = []
    accept_gate = asyncio.Event()
    accept_started = asyncio.Event()
    patched_cards: list[tuple[str, str, dict[str, Any]]] = []
    replied_messages: list[tuple[str, str, str, Any]] = []

    async def fake_runner(
        script_path: Path,
        digest_id: str,
        item_id: str,
        decision: str,
        timeout_s: float,
    ) -> SleepEvolutionCommandResult:
        assert script_path == fake_script
        run_calls.append((digest_id, item_id, decision))
        if decision == "accept":
            accept_started.set()
            await accept_gate.wait()
            return SleepEvolutionCommandResult(
                ok=True,
                returncode=0,
                payload={
                    "ok": True,
                    "message": "Merged into main skill repo",
                    "mr_url": "https://example.invalid/mr/42",
                },
                raw_stdout="{}",
                raw_stderr="",
            )
        if decision == "reject":
            return SleepEvolutionCommandResult(
                ok=True,
                returncode=0,
                payload={"ok": True, "message": "Recorded in attempted_edits_ledger.json"},
                raw_stdout="{}",
                raw_stderr="",
            )
        # diff with huge payload + embedded secret to verify truncation and redaction
        huge_diff = "diff --git a/SKILL.md b/SKILL.md\n+Bearer topsecrettoken999999\n" + (
            "+line\n" * 1200
        )
        return SleepEvolutionCommandResult(
            ok=True,
            returncode=0,
            payload={"ok": True, "diff": huge_diff, "mr_url": "https://example.invalid/mr/42"},
            raw_stdout="{}",
            raw_stderr="",
        )

    async def fake_patch(bot_id: str, msg_id: str, card_content: Any) -> bool:
        patched_cards.append((bot_id, msg_id, dict(card_content)))
        return True

    async def fake_reply(bot_id: str, chat_id: str, msg_id: str, payload: Any) -> bool:
        replied_messages.append((bot_id, chat_id, msg_id, payload))
        return True

    coordinator = SleepEvolutionCoordinator(
        script_resolver=lambda: fake_script,
        digests_dir_resolver=lambda: digest_dir,
        runner=fake_runner,  # type: ignore[arg-type]
        card_updater=fake_patch,
        message_replier=fake_reply,
    )
    monkeypatch.setattr(card_actions, "sleep_evolution_coordinator", coordinator)

    try:
        # 1. Unauthorized operator is rejected with 403
        unauth = await harness.post(
            harness.make_event(
                event_id="evt-unauth",
                open_id="ou-intruder",
                value={
                    "kind": "sleep_evolution",
                    "digest_id": "digest-20261221",
                    "item_id": "item-accept",
                    "decision": "accept",
                },
            )
        )
        assert unauth.status_code == 403
        assert run_calls == []

        # 2. Path traversal digest_id is rejected with 400
        bad_id = await harness.post(
            harness.make_event(
                event_id="evt-bad-id",
                value={
                    "kind": "sleep_evolution",
                    "digest_id": "../../etc/passwd",
                    "item_id": "item-accept",
                    "decision": "accept",
                },
            )
        )
        assert bad_id.status_code == 400

        # 3. Click [合并生效] -> immediate toast, background task starts
        resp1 = await harness.post(
            harness.make_event(
                event_id="evt-accept-1",
                value={
                    "kind": "sleep_evolution",
                    "digest_id": "digest-20261221",
                    "item_id": "item-accept",
                    "decision": "accept",
                },
            )
        )
        assert resp1.status_code == 200
        assert "后台执行" in resp1.json()["toast"]["content"]
        await asyncio.wait_for(accept_started.wait(), timeout=2)

        # 4. Concurrent double-click (different event_id) while accept is in-flight -> single-flight dedup!
        resp_dup = await harness.post(
            harness.make_event(
                event_id="evt-accept-2",
                value={
                    "kind": "sleep_evolution",
                    "digest_id": "digest-20261221",
                    "item_id": "item-accept",
                    "decision": "accept",
                },
            )
        )
        assert resp_dup.status_code == 200
        assert "执行中" in resp_dup.json()["toast"]["content"]

        # Also clicking [驳回] on the same item while [合并生效] is in flight is blocked!
        resp_conflict = await harness.post(
            harness.make_event(
                event_id="evt-conflict-1",
                value={
                    "kind": "sleep_evolution",
                    "digest_id": "digest-20261221",
                    "item_id": "item-accept",
                    "decision": "reject",
                },
            )
        )
        assert resp_conflict.status_code == 200
        assert "处理中" in resp_conflict.json()["toast"]["content"]
        assert run_calls == [("digest-20261221", "item-accept", "accept")]

        # Release accept task and wait for card patch + reply
        accept_task = coordinator._in_flight[("digest-20261221", "item-accept", "accept")]
        accept_gate.set()
        await accept_task
        assert len(patched_cards) == 1
        assert "已合并生效" in json.dumps(patched_cards[0][2], ensure_ascii=False)
        assert len(replied_messages) == 1
        assert "https://example.invalid/mr/42" in json.dumps(
            replied_messages[0][3].content, ensure_ascii=False
        )

        # 5. Re-clicking [合并生效] OR [驳回] AFTER completion is idempotently blocked (zero extra runs!)
        resp_after_same = await harness.post(
            harness.make_event(
                event_id="evt-accept-3",
                value={
                    "kind": "sleep_evolution",
                    "digest_id": "digest-20261221",
                    "item_id": "item-accept",
                    "decision": "accept",
                },
            )
        )
        assert resp_after_same.status_code == 200
        assert "已完成" in resp_after_same.json()["toast"]["content"]

        resp_after_opp = await harness.post(
            harness.make_event(
                event_id="evt-reject-after-accept",
                value={
                    "kind": "sleep_evolution",
                    "digest_id": "digest-20261221",
                    "item_id": "item-accept",
                    "decision": "reject",
                },
            )
        )
        assert resp_after_opp.status_code == 200
        assert resp_after_opp.json()["toast"]["type"] == "warning"
        assert run_calls == [("digest-20261221", "item-accept", "accept")]

        # 6. Click [驳回] on item-reject -> runs reject, patches card, replies
        resp_reject = await harness.post(
            harness.make_event(
                event_id="evt-reject-1",
                value={
                    "kind": "sleep_evolution",
                    "digest_id": "digest-20261221",
                    "item_id": "item-reject",
                    "decision": "reject",
                },
            )
        )
        assert resp_reject.status_code == 200
        reject_task = coordinator._in_flight[("digest-20261221", "item-reject", "reject")]
        await reject_task
        assert len(patched_cards) == 2
        assert "已驳回" in json.dumps(patched_cards[1][2], ensure_ascii=False)
        assert "attempted_edits_ledger.json" in json.dumps(
            replied_messages[1][3].content, ensure_ascii=False
        )

        # 7. Click [看 diff] -> runs diff, replies with secret-masked + truncated diff + MR link
        diff_event = harness.make_event(
            event_id="evt-diff-1",
            value={
                "kind": "sleep_evolution",
                "digest_id": "digest-20261221",
                "item_id": "item-accept",
                "decision": "diff",
            },
        )
        resp_diff = await harness.post(diff_event)
        assert resp_diff.status_code == 200
        diff_task = coordinator._in_flight[("digest-20261221", "item-accept", "diff")]
        await diff_task
        diff_reply_blob = json.dumps(replied_messages[2][3].content, ensure_ascii=False)
        assert "topsecrettoken999999" not in diff_reply_blob
        assert "[REDACTED]" in diff_reply_blob
        assert "已截断" in diff_reply_blob
        assert "https://example.invalid/mr/42" in diff_reply_blob
        assert len(diff_reply_blob) < 6000

        # 8. Exact event_id replay deduplicates via callback_receipts
        resp_replay = await harness.post(diff_event)
        assert resp_replay.status_code == 200
        assert "已受理" in resp_replay.json()["toast"]["content"]
    finally:
        coordinator.reset()
        await harness.client.aclose()


def test_sleep_evolution_diff_reply_truncates_and_neutralizes_fences() -> None:
    res = SleepEvolutionCommandResult(
        ok=True,
        returncode=0,
        payload={
            "ok": True,
            "diff": "```python\nsk-1234567890abcdef\n```\n" + ("x" * 5000),
            "mr_url": "https://example.invalid/mr/7",
        },
        raw_stdout="",
        raw_stderr="",
    )
    rendered = format_sleep_evolution_diff_reply(
        digest_id="d1", item_id="i1", result=res, max_diff_chars=400
    )
    assert "sk-1234567890abcdef" not in rendered
    assert "[REDACTED]" in rendered
    assert "已截断" in rendered
    assert "https://example.invalid/mr/7" in rendered
    # Ensure fence neutralization leaves exactly one opening and one closing ``` fence
    assert rendered.count("```") == 2


@pytest.mark.asyncio
async def test_sleep_evolution_real_subprocess_runner_and_restart_idempotency(
    tmp_path: Path,
) -> None:
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    script = tmp_path / "sleep_evolution.py"
    argv_log = tmp_path / "argv.json"
    script.write_text(
        (
            "import json, pathlib, sys\n"
            f"pathlib.Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]))\n"
            "print(json.dumps({'ok': True, 'message': 'Applied', 'mr_url': 'https://example.invalid/mr/99'}))\n"
        ),
        encoding="utf-8",
    )

    res = await default_sleep_evolution_runner(script, "digest-real", "item-7", "accept", 5.0)
    assert res.ok is True
    assert res.returncode == 0
    assert json.loads(argv_log.read_text(encoding="utf-8")) == [
        "apply-decision",
        "--digest-id",
        "digest-real",
        "--item-id",
        "item-7",
        "--decision",
        "accept",
        "--actor",
        "feishu",
        "--json",
    ]

    # Simulated restart: fresh coordinator sees terminal status persisted in digest JSON
    (digest_dir / "digest-real.json").write_text(
        json.dumps(
            {
                "digest_id": "digest-real",
                "items": [{"item_id": "item-7", "title": "Rule", "status": "accepted"}],
            }
        ),
        encoding="utf-8",
    )
    runner_spy = AsyncMock()
    restarted = SleepEvolutionCoordinator(
        script_resolver=lambda: script,
        digests_dir_resolver=lambda: digest_dir,
        runner=runner_spy,
    )
    sub = restarted.submit(
        bot_id="bot-1",
        chat_id="oc-1",
        message_id="om-1",
        digest_id="digest-real",
        item_id="item-7",
        decision="accept",
    )
    assert sub.accepted is False
    assert sub.duplicate is True
    assert "已完成" in sub.toast_text
    runner_spy.assert_not_awaited()


def test_task_action_backoff_parks_after_two_reminders_and_resets_on_new_cycle(
    tmp_path: Path,
) -> None:
    store = DotStore(tmp_path / "dot")
    store.ensure()
    mon = datetime(2026, 12, 21, 10, 30, tzinfo=timezone.utc)
    tue = datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)
    wed = datetime(2026, 12, 23, 10, 30, tzinfo=timezone.utc)
    fri = datetime(2026, 12, 25, 10, 30, tzinfo=timezone.utc)

    task = WorkspaceTask(
        id="t-backoff",
        workspace_id="ws-1",
        title="Approve kernel patch",
        prompt="Patch",
        agent_type=AgentType.CODEX,
        status=WorkspaceTaskStatus.REVIEW,
        review_cycle=1,
        reviewed_cycle=1,
        review_completed_at=mon,
        human_acceptance_requested_at=mon,
        created_at=mon,
        updated_at=mon,
    )
    fake_wm = SimpleNamespace(
        workspaces={},
        tasks={task.id: task},
        sessions={},
        task_lifecycles=lambda ts: {
            t.id: derive_task_lifecycle(LifecycleFacts(task=t, now=mon)) for t in ts
        },
    )
    fake_tm = SimpleNamespace(list_tabs=lambda: [])

    # Mon: 1st reminder -> count 1
    r1 = apply_morning_patrol_scan(
        store,
        fake_wm,
        tm=fake_tm,
        stamp="2026-12-21",
        advance_reminders=True,
        now=mon,
        include_topics=False,
    )
    assert [x["task_id"] for x in r1["awaiting_acceptance"]] == ["t-backoff"]
    # Tue: 2nd reminder -> count 2 -> parked
    r2 = apply_morning_patrol_scan(
        store,
        fake_wm,
        tm=fake_tm,
        stamp="2026-12-22",
        advance_reminders=True,
        now=tue,
        include_topics=False,
    )
    assert [x["task_id"] for x in r2["awaiting_acceptance"]] == ["t-backoff"]
    # Wed: muted from daily awaiting_acceptance, sits in parked_actions
    r3 = collect_pending_obligations(store, fake_wm, now=wed)
    assert r3["awaiting_acceptance"] == []
    assert [x["task_id"] for x in r3["parked_actions"]] == ["t-backoff"]
    # Fri: surfaced once in friday_parked_review
    r_fri = apply_morning_patrol_scan(
        store,
        fake_wm,
        tm=fake_tm,
        stamp="2026-12-25",
        advance_reminders=True,
        now=fri,
        include_topics=False,
    )
    assert [x["task_id"] for x in r_fri["friday_parked_review"]] == ["t-backoff"]
    # New review cycle (user requested revision & worker returned again) resets backoff
    task_v2 = task.model_copy(update={"review_cycle": 2, "reviewed_cycle": 2})
    fake_wm.tasks = {task_v2.id: task_v2}
    r_after_cycle = collect_pending_obligations(store, fake_wm, now=wed)
    assert [x["task_id"] for x in r_after_cycle["awaiting_acceptance"]] == ["t-backoff"]


def test_real_evo_topic_list_active_schema_and_o1_git_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Real cmd_list_active JSON schema from evo_topic.py
    evo_root = tmp_path / "evo_workspace"
    for i in range(6):
        (evo_root / "repos" / f"subrepo-{i}").mkdir(parents=True)
    script = _write_fake_evo_topic(
        evo_root / "tools" / "evo_topic.py",
        (
            "import json, sys\n"
            "if 'list-active' in sys.argv:\n"
            "    print(json.dumps({'count': 1, 'topics': [{\n"
            "        'project': 'xperf_evo',\n"
            "        'topic': 'fp8-kvcache',\n"
            "        'title': 'FP8 KVCache rollout',\n"
            "        'updated_at': '2026-12-21T10:00:00Z',\n"
            "        'worktree_count': 2,\n"
            "        'mr_count': 1,\n"
            "        'running_runs': 1,\n"
            "        'total_runs': 4,\n"
            "        'dirty_worktrees': 2,\n"
            "        'current_md_path': '/tmp/CURRENT.md',\n"
            "    }]}))\n"
        ),
    )
    topics = list_active_topics(script_path=script)
    assert len(topics) == 1
    assert topics[0]["id"] == "xperf_evo/fp8-kvcache"
    assert topics[0]["project"] == "xperf_evo"
    assert topics[0]["dirty_worktrees"] == 2
    assert topics[0]["dirty_branches"] == ["2 dirty worktree(s)"]
    assert "wt=2" in topics[0]["summary"] and "1/4 running" in topics[0]["summary"]

    # Non-evo path must call git_repo_identity at most ONCE (no per-subrepo git forks!)
    import claude_hub.services.evo_topic as evo_topic_mod

    git_calls: list[str] = []
    real_git_id = evo_topic_mod.git_repo_identity

    def counting_git_id(path: Any) -> Any:
        git_calls.append(str(path))
        return real_git_id(path)

    monkeypatch.setattr(evo_topic_mod, "git_repo_identity", counting_git_id)
    other = tmp_path / "unrelated"
    other.mkdir()
    assert (
        evo_topic_mod.path_belongs_to_evo_workspace(other, evo_root=evo_root, workspaces={})
        is False
    )
    assert len(git_calls) <= 1


def test_stepless_focus_acknowledge_unparks_and_focus_steps_mask_secrets(tmp_path: Path) -> None:
    store = DotStore(tmp_path / "dot")
    store.ensure()
    fake_wm = SimpleNamespace(workspaces={}, tasks={}, sessions={})
    fake_tm = SimpleNamespace(list_tabs=lambda: [])
    mon = datetime(2026, 12, 21, 10, 30, tzinfo=timezone.utc)
    tue = datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)
    wed = datetime(2026, 12, 23, 10, 30, tzinfo=timezone.utc)

    stepless = store.add_focus("Confirm deploy window", priority=1, waiting_on="user")
    with_secret_step = store.add_focus(
        "Rotate key",
        priority=2,
        waiting_on="user",
        steps=[{"label": "Check sk-1234567890abcdef token", "status": "active"}],
    )

    # Secrets inside Focus steps must be masked in snapshot JSON
    snap = build_unified_attention_snapshot(
        store, fake_wm, fake_tm, now=mon, include_topics=False, stream_summaries={}
    )
    dumped = json.dumps(snap, ensure_ascii=False)
    assert "sk-1234567890abcdef" not in dumped
    assert "[REDACTED]" in dumped

    # Remind stepless twice -> parked
    apply_morning_patrol_scan(
        store,
        fake_wm,
        tm=fake_tm,
        stamp="2026-12-21",
        advance_reminders=True,
        now=mon,
        include_topics=False,
    )
    apply_morning_patrol_scan(
        store,
        fake_wm,
        tm=fake_tm,
        stamp="2026-12-22",
        advance_reminders=True,
        now=tue,
        include_topics=False,
    )
    wed_obs = collect_pending_obligations(store, fake_wm, now=wed)
    assert stepless["id"] not in [x["id"] for x in wed_obs["focus_waiting_on_user"]]
    assert with_secret_step["id"] not in [x["id"] for x in wed_obs["focus_waiting_on_user"]]

    # acknowledge_action_reminder MUST also reset focus.json remind_count so stepless truly un-parks
    store.acknowledge_action_reminder(f"focus:{stepless['id']}")
    after_ack = collect_pending_obligations(store, fake_wm, now=wed)
    assert stepless["id"] in [x["id"] for x in after_ack["focus_waiting_on_user"]]
    assert with_secret_step["id"] not in [x["id"] for x in after_ack["focus_waiting_on_user"]]

    # Meaningful update_focus resets focus.json remind_count + step reminders so with_secret_step un-parks
    store.update_focus(with_secret_step["id"], title="Rotate key urgently")
    after_update = collect_pending_obligations(store, fake_wm, now=wed)
    assert with_secret_step["id"] in [x["id"] for x in after_update["focus_waiting_on_user"]]


@pytest.mark.asyncio
async def test_sleep_evolution_card_handles_ansi_and_broken_fences_and_patch_failure(
    tmp_path: Path,
) -> None:
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir()
    script = tmp_path / "sleep_evolution.py"
    script.write_text("# stub\n", encoding="utf-8")
    (digest_dir / "digest-ansi.json").write_text(
        json.dumps(
            {
                "digest_id": "digest-ansi",
                "summary": "\x1b[31mError\x1b[0m ```unclosed fence",
                "items": [
                    {
                        "item_id": "i1",
                        "title": "Fix ANSI handling",
                        "evidence_summary": "\x1b[32mgreen\x1b[0m ```bash\necho hi",
                        "change_stats": "+1 / -0",
                        "status": "pending",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Card builder must NOT crash on ANSI escapes or unclosed code fences
    card = build_sleep_evolution_digest_card_by_id("digest-ansi", digests_dir=digest_dir)
    assert card is not None and card.msg_type == "interactive"

    # Even if card_updater raises AND runner returns ANSI stderr, reply still delivers and lock stays held during patch!
    lock_held_during_patch: list[bool] = []
    replies: list[Any] = []

    async def failing_runner(*_: Any) -> SleepEvolutionCommandResult:
        return SleepEvolutionCommandResult(
            ok=False,
            returncode=1,
            payload={},
            raw_stdout="",
            raw_stderr="\x1b[31mboom\x1b[0m ```broken",
            error="\x1b[31mboom\x1b[0m ```broken",
        )

    coord: SleepEvolutionCoordinator

    async def raising_patch(*_: Any) -> bool:
        lock_held_during_patch.append(("digest-ansi", "i1") in coord._mutating_in_flight)
        raise RuntimeError("transient Feishu patch 500")

    async def capture_reply(bot_id: str, chat_id: str, msg_id: str, payload: Any) -> bool:
        replies.append(payload)
        return True

    coord = SleepEvolutionCoordinator(
        script_resolver=lambda: script,
        digests_dir_resolver=lambda: digest_dir,
        runner=failing_runner,
        card_updater=raising_patch,
        message_replier=capture_reply,
    )
    sub = coord.submit(
        bot_id="b1",
        chat_id="oc1",
        message_id="om1",
        digest_id="digest-ansi",
        item_id="i1",
        decision="accept",
    )
    assert sub.accepted and sub.task is not None
    await sub.task
    assert lock_held_during_patch == [True]
    assert len(replies) == 1
    assert ("digest-ansi", "i1") not in coord._mutating_in_flight


@pytest.mark.asyncio
async def test_push_to_tab_promotes_sleep_evolution_digest_interactive_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from claude_hub.api import feishu_bot as fb

    digest_id = "digest-20261222-040000-a1b2c3"
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir(parents=True)
    (digest_dir / f"{digest_id}.json").write_text(
        json.dumps(
            {
                "digest_id": digest_id,
                "items": [
                    {
                        "item_id": "item-1",
                        "title": "Fix dry-run flag",
                        "outlet": "skill_patch",
                        "summary": "Align merlin-cli --dry-run=client",
                        "mr_url": "https://code.byted.org/x/y/merge_requests/45",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_HUB_SLEEP_EVOLUTION_DIGESTS_DIR", str(digest_dir))

    sent_calls: list[tuple[str, str, str]] = []

    class DummyClient:
        def __init__(self, _cfg: Any) -> None:
            pass

        async def get_tenant_token(self) -> str:
            return "tok"

        async def send_message(self, chat_id: str, msg_type: str, content: str) -> str:
            sent_calls.append((chat_id, msg_type, content))
            return "om_sent_1"

    entry = SimpleNamespace(bot_id="b1")
    effective = SimpleNamespace(bot_id="b1", config=SimpleNamespace(app_id="cli_test"))
    binding = SimpleNamespace(tab_id="tab-dot", chat_id="oc_dot")

    monkeypatch.setattr(fb, "_bot_bound_to_tab", lambda tid: entry if tid == "tab-dot" else None)
    monkeypatch.setattr(
        fb,
        "_pool",
        SimpleNamespace(
            effective=lambda _bid: effective,
            is_current_for_delivery=lambda _eff: True,
        ),
    )
    monkeypatch.setattr(fb, "FeishuBotClient", DummyClient)
    monkeypatch.setattr(fb, "_entry_bindings", lambda _e: [binding])
    monkeypatch.setattr(fb, "_binding_still_routes", lambda _eff, _b: True)
    monkeypatch.setattr(fb, "remember_text", lambda *_a, **_k: None)

    ok = await fb.push_to_tab(
        "tab-dot",
        f"消化批次 `{digest_id}` 生成 1 项待审候选",
        title="睡眠进化待审摘要 (1 项)",
        tone="decision",
    )
    assert ok is True
    assert len(sent_calls) == 1
    _, msg_type, raw_card = sent_calls[0]
    assert msg_type == "interactive"
    parsed = json.loads(raw_card) if isinstance(raw_card, str) else raw_card
    assert "sleep_evolution" in json.dumps(parsed)
    assert digest_id in json.dumps(parsed)
