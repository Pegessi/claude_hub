"""CI context byte budget guards and TurnPack consecutive-turn incremental diff verification.

Locks explicit UTF-8 byte ceilings for Dot SessionPack, Dot TurnPack (baseline and
incremental diff), Worker bootstrap/assignment prompts, Blind Reviewer prompts, and
CLI runtime guidance blocks so prompt inflation cannot silently degrade Prompt Cache
hit rates or crowd model context windows.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from claude_hub.models.schemas import (
    AgentReport,
    AgentReportState,
    AgentType,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    SessionKind,
    Workspace,
    WorkspaceSessionRole,
    WorkspaceTask,
    WorkspaceTaskExecutionComplexity,
    WorkspaceTaskMode,
    WorkspaceTaskRecipe,
    WorkspaceTaskStatus,
)
from claude_hub.services.agent_execution_policy import EXECUTION_POLICY
from claude_hub.services.agent_stream.providers.guidance import (
    HUB_RUNTIME_GUIDANCE,
    QUESTION_PROTOCOL_GUIDANCE,
    SUBAGENT_HUB_RUNTIME_GUIDANCE,
)
from claude_hub.services.dot import Card, DotService, DotStore
from claude_hub.services.dot.context import (
    _WORKER_PREF_TOTAL_CHARS,
    SESSION_PACK_CHARS,
    TURN_PACK_CHARS,
    TURN_PACK_DIFF_MAX_AGE,
    TURN_PACK_DIFF_MAX_TURNS,
    build_session_pack,
    build_turn_pack,
    recall_worker_preferences,
    reset_turn_pack_snapshot,
)
from claude_hub.services.dot.index import DotIndex
from claude_hub.services.dot.prompts import (
    BRIEF_TEMPLATE,
    DEFAULT_ROLE,
    MORNING_PATROL_MESSAGE,
    TIDY_MESSAGE,
    TOOL_GUIDE,
    TURN_RULES,
    WAKE_MESSAGE,
)
from claude_hub.services.workspace_manager import WorkspaceManager
from claude_hub.services.workspace_manager.prompts import (
    BLIND_REVIEW_RULES,
    CONTEXT_BUDGET_JSON_PATH,
    get_context_budgets,
    load_context_budget_config,
    utf8_byte_len,
)


def _populate_typical_dot_store(tmp_path: Path) -> tuple[DotStore, DotIndex, dict[str, str]]:
    store = DotStore(tmp_path / "dot")
    store.ensure()
    f1 = store.add_focus(
        "Ship TurnPack incremental diff & CI byte lock",
        why="Avoid resending unchanged Focus/Work/Memory/Obligations every turn",
        priority=1,
        steps=[
            {"label": "Inspect context.py", "status": "done"},
            {"label": "Implement snapshot diff", "status": "active"},
            {"label": "Add test_context_budget.py", "status": "todo"},
        ],
        waiting_on="agent",
    )
    f2 = store.add_focus(
        "Approve KVCache canary rollout",
        why="Waiting on user sign-off after P99 check",
        priority=1,
        steps=[{"label": "Verify canary metrics", "status": "done"}],
        waiting_on="user",
    )
    f3 = store.add_focus(
        "Keep Claude Hub prompt cache hit rate >90%",
        why="Prefix stability across long sessions",
        priority=2,
    )
    f4 = store.add_focus(
        "Review realtime triage noise floor",
        why="Suppress self-replied threads",
        priority=3,
    )
    f5 = store.add_focus(
        "Audit daily token usage attribution",
        why="Ensure provider segments reconcile cleanly",
        priority=3,
    )
    for idx in range(1, 9):
        store.upsert_work(
            f"task-{idx:02d}",
            workspace_id="ws-claude-hub",
            title=f"Subsystem optimization work item #{idx:02d} for runtime and context efficiency",
            status="working" if idx < 7 else "review",
            watched=(idx % 2 == 0),
        )
    for idx in range(1, 4):
        store.save_card(
            Card(
                id=f"k-cache-note-{idx}",
                kind="knowledge",
                title=f"Prompt cache prefix optimization note #{idx}",
                summary=f"Keep static system prompt fixed and diff per-turn context #{idx}",
                body=(
                    f"Detailed architectural guidance #{idx}: avoid repeating unchanged task tables "
                    f"and focus cards on every turn so prompt cache and attention stay sharp."
                ),
                scope="contextual",
            )
        )
    index = DotIndex(store)
    return (
        store,
        index,
        {
            "f1": f1["id"],
            "f2": f2["id"],
            "f3": f3["id"],
            "f4": f4["id"],
            "f5": f5["id"],
        },
    )


def test_context_budget_json_schema_and_completeness() -> None:
    assert CONTEXT_BUDGET_JSON_PATH.is_file()
    config = load_context_budget_config()
    assert config["version"] == 1
    budgets = get_context_budgets()
    required_keys = {
        "dot_session_pack_default_bytes",
        "dot_session_pack_max_bytes",
        "dot_default_role_bytes",
        "dot_turn_rules_bytes",
        "dot_tool_guide_bytes",
        "dot_brief_template_bytes",
        "dot_wake_message_bytes",
        "dot_tidy_message_bytes",
        "dot_morning_patrol_message_bytes",
        "dot_turn_pack_max_bytes",
        "dot_turn_pack_baseline_typical_bytes",
        "dot_turn_pack_incremental_unchanged_bytes",
        "dot_turn_pack_incremental_single_delta_bytes",
        "dot_turn_pack_min_multi_turn_savings_ratio",
        "worker_bootstrap_prompt_bytes",
        "dispatcher_bootstrap_prompt_bytes",
        "worker_assignment_reviewed_bytes",
        "worker_assignment_subagent_bytes",
        "worker_preferences_max_bytes",
        "execution_policy_bytes",
        "blind_review_rules_bytes",
        "reviewer_bootstrap_prompt_bytes",
        "blind_review_prompt_typical_bytes",
        "cli_hub_runtime_guidance_bytes",
        "cli_subagent_runtime_guidance_bytes",
        "cli_question_protocol_guidance_bytes",
    }
    assert required_keys.issubset(budgets.keys())
    for key in required_keys:
        val = budgets[key]
        if key.endswith("_ratio"):
            assert isinstance(val, float) and 0.4 <= val < 1.0, key
        else:
            assert isinstance(val, int) and val > 200, key


def test_dot_session_pack_and_static_prompt_byte_budgets(tmp_path: Path) -> None:
    budgets = get_context_budgets()
    assert utf8_byte_len(DEFAULT_ROLE) <= int(budgets["dot_default_role_bytes"])
    assert utf8_byte_len(TURN_RULES) <= int(budgets["dot_turn_rules_bytes"])
    assert utf8_byte_len(TOOL_GUIDE) <= int(budgets["dot_tool_guide_bytes"])
    assert utf8_byte_len(BRIEF_TEMPLATE) <= int(budgets["dot_brief_template_bytes"])
    assert utf8_byte_len(WAKE_MESSAGE) <= int(budgets["dot_wake_message_bytes"])
    assert utf8_byte_len(TIDY_MESSAGE) <= int(budgets["dot_tidy_message_bytes"])
    assert utf8_byte_len(MORNING_PATROL_MESSAGE) <= int(budgets["dot_morning_patrol_message_bytes"])

    store = DotStore(tmp_path / "dot")
    store.ensure()
    default_pack = build_session_pack(store)
    assert utf8_byte_len(default_pack) <= int(budgets["dot_session_pack_default_bytes"])

    # Crowded store with custom identity, lessons, and standing `scope="always"` cards
    store.update_identity(name="Jarvis Prime")
    for idx in range(15):
        store.add_lesson(f"When delegating complex task #{idx}, attach exact verification command.")
    for idx in range(25):
        store.save_card(
            Card(
                id=f"u-pref-{idx:02d}",
                kind="user",
                title=f"Standing user preference #{idx:02d}",
                summary="Keep responses concise, structured, and backed by file:line evidence "
                + ("x" * 80),
                importance=5,
                scope="always",
            )
        )
    crowded_pack = build_session_pack(store)
    assert len(crowded_pack) <= SESSION_PACK_CHARS
    assert utf8_byte_len(crowded_pack) <= int(budgets["dot_session_pack_max_bytes"])


def test_worker_reviewer_and_cli_guidance_byte_budgets(tmp_path: Path) -> None:
    budgets = get_context_budgets()

    # CLI & provider runtime guidance blocks
    assert utf8_byte_len(EXECUTION_POLICY) <= int(budgets["execution_policy_bytes"])
    assert utf8_byte_len(HUB_RUNTIME_GUIDANCE) <= int(budgets["cli_hub_runtime_guidance_bytes"])
    assert utf8_byte_len(SUBAGENT_HUB_RUNTIME_GUIDANCE) <= int(
        budgets["cli_subagent_runtime_guidance_bytes"]
    )
    assert utf8_byte_len(QUESTION_PROTOCOL_GUIDANCE) <= int(
        budgets["cli_question_protocol_guidance_bytes"]
    )
    assert utf8_byte_len(BLIND_REVIEW_RULES) <= int(budgets["blind_review_rules_bytes"])

    # Worker preferences guardrail block under heavy load
    store = DotStore(tmp_path / "dot")
    store.ensure()
    for idx in range(10):
        store.save_card(
            Card(
                id=f"u-guard-{idx:02d}",
                kind="user",
                title=f"Engineering guardrail #{idx:02d}",
                summary="Always run check-staged and keep worktrees isolated " + ("g" * 90),
                scope="always",
                shared_with_workers=True,
                importance=5,
            )
        )
        store.save_card(
            Card(
                id=f"k-ctx-{idx:02d}",
                kind="knowledge",
                title=f"SQLite migration rule #{idx:02d}",
                summary="Use WAL mode on storage.sqlite3 " + ("m" * 90),
                scope="workspace:ws-1",
                shared_with_workers=True,
                importance=4,
            )
        )
    pref_block = recall_worker_preferences(
        "ws-1",
        "claude_hub",
        "SQLite migration rule on storage.sqlite3",
        writable=True,
        store=store,
    )
    assert len(pref_block) <= _WORKER_PREF_TOTAL_CHARS
    assert utf8_byte_len(pref_block) <= int(budgets["worker_preferences_max_bytes"])

    # Worker and Blind Reviewer prompt builders
    wm = WorkspaceManager.__new__(WorkspaceManager)
    wm.workspaces = {}
    wm.tasks = {}
    wm.sessions = {}
    wm.reports = {}
    wm._feedback_store = lambda: Mock(lesson_context_payload=lambda *a, **k: [])  # type: ignore[method-assign]
    now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    ws = Workspace(
        id="ws-1",
        name="claude_hub",
        path="/workspace/claude_hub",
        default_branch="main",
        session_prefix="ch",
        target=ExecutionTarget.LOCAL,
        created_at=now,
        updated_at=now,
    )
    worker_sess = ManagedSession(
        id="claude-hub-agent-1",
        workspace_id="ws-1",
        tab_id="tab-1",
        role=WorkspaceSessionRole.ORCHESTRATOR,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=ManagedSessionStatus.IDLE,
        title="Worker 1",
        workspace_path="/workspace/claude_hub_worktree/feat-1",
        tmux_session="",
        created_at=now,
        updated_at=now,
    )
    reviewer_sess = worker_sess.model_copy(
        update={"id": "claude-hub-reviewer-1", "role": WorkspaceSessionRole.REVIEWER}
    )
    task = WorkspaceTask(
        id="task-1",
        workspace_id="ws-1",
        title="Implement TurnPack diff",
        prompt="Add TurnPack incremental diff and CI budget test.",
        goal="Reduce TurnPack token overhead and lock prompt byte budgets.",
        done_when=["1) TurnPack diff works", "2) CI budget test passes"],
        out_of_scope=["Do not modify providers"],
        agent_type=AgentType.CLAUDE,
        task_mode=WorkspaceTaskMode.REVIEWED,
        recipe=WorkspaceTaskRecipe.SPEC_IMPLEMENT_REVIEW,
        execution_complexity=WorkspaceTaskExecutionComplexity.AUTO,
        status=WorkspaceTaskStatus.WORKING,
        session_id=worker_sess.id,
        worktree_path="/workspace/claude_hub_worktree/feat-1",
        worktree_branch="feat/turnpack-diff",
        created_at=now,
        updated_at=now,
    )
    subagent_task = task.model_copy(
        update={
            "task_mode": WorkspaceTaskMode.SUBAGENT,
            "recipe": WorkspaceTaskRecipe.TRIAGE_DIAGNOSE,
        }
    )
    trigger_report = AgentReport(
        id="rep-1",
        workspace_id="ws-1",
        task_id="task-1",
        session_id=worker_sess.id,
        state=AgentReportState.READY_FOR_REVIEW,
        message="Implemented TurnPack diff and verified tests.",
        changed_files=["backend/claude_hub/services/dot/context.py"],
        validation="pytest tests/test_context_budget.py => PASS",
        risks="none",
        created_at=now,
    )

    worker_boot = wm._build_workspace_agent_prompt(ws, worker_sess)
    dispatcher_boot = wm._build_dispatcher_bootstrap_prompt(ws, worker_sess)
    reviewer_boot = wm._build_reviewer_bootstrap_prompt(ws, reviewer_sess)
    worker_assign = wm._build_task_assignment_prompt(ws, task, worker_sess, lesson_context=[])
    subagent_assign = wm._build_subagent_assignment_prompt(
        ws, subagent_task, worker_sess, lesson_context=[]
    )
    blind_review = wm._build_review_prompt(
        ws, task, reviewer_sess, trigger_report, lesson_context=[]
    )

    assert utf8_byte_len(worker_boot) <= int(budgets["worker_bootstrap_prompt_bytes"])
    assert utf8_byte_len(dispatcher_boot) <= int(budgets["dispatcher_bootstrap_prompt_bytes"])
    assert utf8_byte_len(reviewer_boot) <= int(budgets["reviewer_bootstrap_prompt_bytes"])
    assert utf8_byte_len(worker_assign) <= int(budgets["worker_assignment_reviewed_bytes"])
    assert utf8_byte_len(subagent_assign) <= int(budgets["worker_assignment_subagent_bytes"])
    assert utf8_byte_len(blind_review) <= int(budgets["blind_review_prompt_typical_bytes"])


def test_turn_pack_incremental_diff_and_multi_turn_savings(tmp_path: Path) -> None:
    budgets = get_context_budgets()
    store, index, focus_ids = _populate_typical_dot_store(tmp_path)
    t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)

    obligations_t1 = {
        "awaiting_acceptance": [
            {
                "task_id": "task-07",
                "workspace_id": "ws-claude-hub",
                "title": "Subsystem optimization work item #07",
                "status": "review",
                "reason": "awaiting_acceptance",
            }
        ],
        "needs_input": [],
        "failed": [],
        "focus_waiting_on_user": [
            {
                "id": focus_ids["f2"],
                "title": "Approve KVCache canary rollout",
                "priority": 1,
            }
        ],
    }

    # Turn 1: Full baseline
    pack1 = build_turn_pack(
        store,
        index,
        "How is the prompt cache prefix optimization going?",
        first_turn=True,
        session_turn=1,
        now=t0,
        wake=False,
        obligations=obligations_t1,
    )
    assert not pack1.is_incremental
    assert set(pack1.snapshot["sections"].keys()) == {"focus", "work", "memory", "obligations"}
    for sec in ("focus", "work", "memory", "obligations"):
        assert pack1.snapshot["sections"][sec]["fingerprint"]
        assert len(pack1.snapshot["sections"][sec]["items"]) > 0
    assert len(pack1.text) <= TURN_PACK_CHARS
    assert utf8_byte_len(pack1.text) <= int(budgets["dot_turn_pack_baseline_typical_bytes"])
    assert "incremental diff (+/~/-)" not in pack1.text

    # Turn 2: Consecutive turn with ZERO state changes -> 1-line unchanged marker per section
    pack2 = build_turn_pack(
        store,
        index,
        "How is the prompt cache prefix optimization going?",
        first_turn=False,
        session_turn=2,
        now=t0 + timedelta(minutes=2),
        wake=False,
        obligations=obligations_t1,
    )
    assert pack2.is_incremental
    assert "incremental diff (+/~/-)" in pack2.text
    assert "- (unchanged (5):" in pack2.text
    assert "- (unchanged (8):" in pack2.text
    assert "- (unchanged (2):" in pack2.text
    assert "- (unchanged (3):" in pack2.text
    # Full descriptions are NOT repeated on unchanged consecutive turns
    assert "Avoid resending unchanged Focus/Work/Memory/Obligations" not in pack2.text
    assert "Detailed architectural guidance #1" not in pack2.text
    assert utf8_byte_len(pack2.text) <= int(budgets["dot_turn_pack_incremental_unchanged_bytes"])

    # Turn 3: Partial delta (+ added, ~ changed, - removed)
    store.update_focus(
        focus_ids["f1"],
        steps=[
            {"label": "Inspect context.py", "status": "done"},
            {"label": "Implement snapshot diff", "status": "done"},
            {"label": "Add test_context_budget.py", "status": "active"},
        ],
    )
    store.update_focus(focus_ids["f4"], status="done")  # removed from active focus
    f6 = store.add_focus("Verify CI gate on branch", why="Final check", priority=2)  # added
    store.upsert_work(
        "task-01",
        workspace_id="ws-claude-hub",
        title="Subsystem optimization work item #01 for runtime and context efficiency",
        status="review",
        watched=False,
    )  # changed status working -> review
    store.upsert_work("task-02", closed=True)  # removed from active work
    store.upsert_work(
        "task-09",
        workspace_id="ws-claude-hub",
        title="Add context budget unit test suite",
        status="working",
        watched=False,
    )  # added to active work
    obligations_t3 = {
        "awaiting_acceptance": [
            {
                "task_id": "task-07",
                "workspace_id": "ws-claude-hub",
                "title": "Subsystem optimization work item #07",
                "status": "review",
                "reason": "awaiting_acceptance",
            },
            {
                "task_id": "task-01",
                "workspace_id": "ws-claude-hub",
                "title": "Subsystem optimization work item #01",
                "status": "review",
                "reason": "awaiting_acceptance",
            },
        ],
        "needs_input": [],
        "failed": [],
        "focus_waiting_on_user": [],  # f2 obligation resolved!
    }

    pack3 = build_turn_pack(
        store,
        index,
        "How is the prompt cache prefix optimization going?",
        first_turn=False,
        session_turn=3,
        now=t0 + timedelta(minutes=4),
        wake=False,
        obligations=obligations_t3,
    )
    assert pack3.is_incremental
    # Focus delta: ~ f1, + f6, - f4, 3 unchanged
    assert f"~ [{focus_ids['f1']}]" in pack3.text
    assert f"+ [{f6['id']}]" in pack3.text
    assert f"- [{focus_ids['f4']}] (removed)" in pack3.text
    assert "- (3 unchanged:" in pack3.text
    # Work delta: ~ task-01, + task-09, - task-02, 6 unchanged
    assert "~ [task-01]" in pack3.text
    assert "+ [task-09]" in pack3.text
    assert "- [task-02] (removed)" in pack3.text
    assert "- (6 unchanged:" in pack3.text
    # Obligations delta: + task-01, - f2, 1 unchanged (task-07)
    assert "+ [task-01]" in pack3.text
    assert f"- [{focus_ids['f2']}] (removed)" in pack3.text
    assert "- (1 unchanged: [task-07])" in pack3.text

    # Single-item delta budget check: change 1 work item on turn 4 while others stay unchanged
    store.upsert_work(
        "task-09",
        workspace_id="ws-claude-hub",
        title="Add context budget unit test suite",
        status="review",
        watched=False,
    )
    pack4_single_delta = build_turn_pack(
        store,
        index,
        "How is the prompt cache prefix optimization going?",
        first_turn=False,
        session_turn=4,
        now=t0 + timedelta(minutes=6),
        wake=False,
        obligations=obligations_t3,
    )
    assert pack4_single_delta.is_incremental
    assert "~ [task-09]" in pack4_single_delta.text
    assert utf8_byte_len(pack4_single_delta.text) <= int(
        budgets["dot_turn_pack_incremental_single_delta_bytes"]
    )

    # Quantify 10-turn conversation savings (Turn 1 baseline + 6 unchanged + 3 delta turns)
    baseline_each = utf8_byte_len(
        build_turn_pack(
            store,
            index,
            "How is the prompt cache prefix optimization going?",
            first_turn=True,
            session_turn=1,
            now=t0,
            wake=False,
            obligations=obligations_t3,
            force_baseline=True,
        ).text
    )
    full_10_turns_bytes = utf8_byte_len(pack1.text) + 9 * baseline_each
    incremental_10_turns_bytes = (
        utf8_byte_len(pack1.text)
        + 6 * utf8_byte_len(pack2.text)
        + 2 * utf8_byte_len(pack4_single_delta.text)
        + utf8_byte_len(pack3.text)
    )
    savings_ratio = 1.0 - (incremental_10_turns_bytes / full_10_turns_bytes)
    assert savings_ratio >= float(budgets["dot_turn_pack_min_multi_turn_savings_ratio"])


def test_turn_pack_baseline_resets_on_time_gap_turn_span_rotation_and_rollback(
    tmp_path: Path,
) -> None:
    store, index, focus_ids = _populate_typical_dot_store(tmp_path)
    t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)

    p1 = build_turn_pack(
        store,
        index,
        "prompt cache",
        first_turn=True,
        session_turn=1,
        now=t0,
        wake=False,
    )
    assert not p1.is_incremental

    p2 = build_turn_pack(
        store,
        index,
        "prompt cache",
        first_turn=False,
        session_turn=2,
        now=t0 + timedelta(minutes=5),
        wake=False,
    )
    assert p2.is_incremental

    # 1. Time gap > TURN_PACK_DIFF_MAX_AGE automatically triggers full baseline
    p_after_gap = build_turn_pack(
        store,
        index,
        "prompt cache",
        first_turn=False,
        session_turn=3,
        now=t0 + TURN_PACK_DIFF_MAX_AGE + timedelta(minutes=6),
        wake=False,
    )
    assert not p_after_gap.is_incremental
    assert f"- [{focus_ids['f1']}]" in p_after_gap.text

    # 2. Exceeding TURN_PACK_DIFF_MAX_TURNS since last baseline triggers full baseline refresh
    p_span_refresh = build_turn_pack(
        store,
        index,
        "prompt cache",
        first_turn=False,
        session_turn=3 + TURN_PACK_DIFF_MAX_TURNS,
        now=t0 + TURN_PACK_DIFF_MAX_AGE + timedelta(minutes=10),
        wake=False,
    )
    assert not p_span_refresh.is_incremental

    # 3. DotService session rotation and yield/failed turn rollback
    reset_turn_pack_snapshot(store)
    service = DotService(store)
    store.update_state(tab_id="tab-dot-diff")

    turn1 = service.prepare_turn("prompt cache", None)
    assert "incremental diff (+/~/-)" not in turn1.turn_pack
    assert service.associate_conversation(
        "conv-diff-1",
        prepared_generation=turn1.prepared_generation,
        tab_id="tab-dot-diff",
    )

    # Modify focus, prepare wake turn, then yield_turn() -> snapshot rolls back so next turn still sees the change!
    store.update_focus(focus_ids["f3"], title="Updated cache target >95%")
    store.add_inbox("task_ready", "Task ready")
    wake_plan = service.prepare_turn(WAKE_MESSAGE, "conv-diff-1")
    assert f"~ [{focus_ids['f3']}]" in wake_plan.turn_pack
    service.mark_delivered(wake_plan.delivery_id)
    service.yield_turn()

    # After yield_turn rollback, the next turn still reports f3 as `~` changed!
    user_after_yield = service.prepare_turn("status?", "conv-diff-1")
    assert f"~ [{focus_ids['f3']}]" in user_after_yield.turn_pack

    # 4. Failed _turn_ended rolls back snapshot so retry turn still sees the delta
    store.update_focus(focus_ids["f5"], title="Updated attribution check")
    failed_turn = service.prepare_turn("check attribution", "conv-diff-1")
    assert f"~ [{focus_ids['f5']}]" in failed_turn.turn_pack
    service._turn_ended(
        None,
        None,
        service._utc_now().isoformat(),
        failed=True,
        cancelled=False,
    )
    retry_after_fail = service.prepare_turn("check attribution again", "conv-diff-1")
    assert f"~ [{focus_ids['f5']}]" in retry_after_fail.turn_pack

    # 5. Requesting rotation resets to full baseline on next turn
    service.request_rotation()
    after_rotate = service.prepare_turn("fresh start", "conv-diff-1")
    assert after_rotate.rotate and after_rotate.new_session
    assert "incremental diff (+/~/-)" not in after_rotate.turn_pack
    assert f"- [{focus_ids['f1']}]" in after_rotate.turn_pack
