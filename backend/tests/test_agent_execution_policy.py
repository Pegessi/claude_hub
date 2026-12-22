from datetime import datetime

import pytest

from claude_hub.models import (
    AgentType,
    WorkspaceTask,
    WorkspaceTaskExecutionComplexity,
    WorkspaceTaskMode,
    WorkspaceTaskStatus,
)
from claude_hub.services.agent_execution_policy import (
    EXECUTION_POLICY,
    SUBAGENT_EXECUTION_POLICY,
)
from claude_hub.services.agent_stream.native import HUB_RUNTIME_GUIDANCE
from claude_hub.services.agent_stream.providers.guidance import SUBAGENT_HUB_RUNTIME_GUIDANCE
from claude_hub.services.workspace_manager import workspace_manager


def test_shared_policy_separates_tracking_source_and_execution() -> None:
    assert "One Task per independent goal" in EXECUTION_POLICY
    assert "do not create local bookkeeping Tasks" in EXECUTION_POLICY
    assert "execution_control=initiator" not in EXECUTION_POLICY
    assert "same Task ID" in EXECUTION_POLICY
    assert "native subagents" in EXECUTION_POLICY
    assert "short local read-only lookups" in EXECUTION_POLICY
    assert (
        "claude-hub agent run [--background] [--tier primary|lightweight] --prompt-file -"
        in EXECUTION_POLICY
    )
    assert "omit `--provider`/`--model`" in EXECUTION_POLICY
    assert "--create-task --worktree [--task-mode reviewed]" in EXECUTION_POLICY
    assert "--task-id <id>" in EXECUTION_POLICY
    assert "creates no Task" in EXECUTION_POLICY
    assert "never guess available quota" in EXECUTION_POLICY
    # Contract-first disjoint fan-out: the threshold and the ownership rule.
    assert "disjoint write scopes" in EXECUTION_POLICY
    assert "roughly 3+ independent files" in EXECUTION_POLICY
    assert "one writer per scope" in EXECUTION_POLICY
    assert "base/head" in EXECUTION_POLICY and "stop_condition" in EXECUTION_POLICY
    assert "Batch independent reads and checks in one call" in EXECUTION_POLICY
    assert "routine progress to the Task" in EXECUTION_POLICY
    assert "do not send commands to agent tmux sessions" in EXECUTION_POLICY
    assert "bounded exploratory fan-out" in SUBAGENT_EXECUTION_POLICY
    assert "agent run" not in SUBAGENT_EXECUTION_POLICY
    assert "bounded exploratory fan-out" in SUBAGENT_HUB_RUNTIME_GUIDANCE


def test_native_guidance_uses_task_cli_without_implied_dispatch() -> None:
    for command in (
        "task context",
        "task handoff",
        "task start",
        "task run",
    ):
        assert command in HUB_RUNTIME_GUIDANCE
    assert "task register" not in HUB_RUNTIME_GUIDANCE
    assert "never local bookkeeping" in HUB_RUNTIME_GUIDANCE
    assert "keeps the Task ID" in HUB_RUNTIME_GUIDANCE
    assert "whole Task" in HUB_RUNTIME_GUIDANCE
    assert "substep" in HUB_RUNTIME_GUIDANCE
    assert "claude-hub work create" not in HUB_RUNTIME_GUIDANCE
    assert "do not send commands to agent tmux" in HUB_RUNTIME_GUIDANCE


def test_native_guidance_teaches_one_call_subagent_recipe() -> None:
    assert "Hub subagents (`claude-hub agent run --background`)" in HUB_RUNTIME_GUIDANCE
    assert "Subagent Priority" in HUB_RUNTIME_GUIDANCE
    assert "--create-task --worktree [--task-mode reviewed]" in HUB_RUNTIME_GUIDANCE
    assert "plain `agent run` for read-only/triage (no Task)" in HUB_RUNTIME_GUIDANCE
    assert "never wrap `agent run` in a background shell" in HUB_RUNTIME_GUIDANCE


@pytest.mark.parametrize(
    "complexity",
    [WorkspaceTaskExecutionComplexity.SIMPLE, WorkspaceTaskExecutionComplexity.COMPLEX],
)
def test_workspace_assignment_keeps_managed_report_channel(
    complexity: WorkspaceTaskExecutionComplexity,
) -> None:
    now = datetime.utcnow()
    task = WorkspaceTask(
        id="task-1",
        workspace_id="ws-1",
        agent_type=AgentType.CLAUDE,
        title="T",
        prompt="P",
        status=WorkspaceTaskStatus.WORKING,
        task_mode=WorkspaceTaskMode.REVIEWED,
        execution_complexity=complexity,
        created_at=now,
        updated_at=now,
    )
    block = workspace_manager._execution_complexity_assignment_block(task)
    context = workspace_manager._task_context_contract_block()
    assert "already assigned workspace-controlled Task" in context
    assert "managed report endpoint" in context
    assert "do not switch to initiator progress" in context
    # Long orchestration policy belongs only to complex autonomous work;
    # ordinary reviewed assignments retain the managed report channel above.
    assert block == ""


def test_guidance_keeps_key_secrecy_acceptance_and_ownership_boundaries() -> None:
    assert HUB_RUNTIME_GUIDANCE.count(EXECUTION_POLICY) == 1
    assert (
        "Reporter keys permit progress, whole-Task completion and release" in HUB_RUNTIME_GUIDANCE
    )
    assert "not other Task management" in HUB_RUNTIME_GUIDANCE
    assert "a tracking role does not narrow that permission" in HUB_RUNTIME_GUIDANCE
    assert "authorize subagent access explicitly" in HUB_RUNTIME_GUIDANCE
    assert "never chat, logs, reports or command output" in HUB_RUNTIME_GUIDANCE
    assert "does not complete the whole Task" in HUB_RUNTIME_GUIDANCE
    assert "Preserve human acceptance and independent review" in HUB_RUNTIME_GUIDANCE
    # Process detail is loaded on demand instead of carried every turn.
    assert "--help" in HUB_RUNTIME_GUIDANCE
    assert "Never use provider-native CreateCronJob" in HUB_RUNTIME_GUIDANCE


def test_concise_guidance_retains_feedback_and_schedule_boundaries() -> None:
    for command in (
        "lessons context",
        "lessons sources",
        "lessons capture ",
        "lessons get",
        "--kind hub_task --help",
        "tab message",
        "tab message-status",
        "--kind tab_message",
        "schedule list",
        "schedule delete",
    ):
        assert command in HUB_RUNTIME_GUIDANCE
    assert (
        "create one only when the user requests a scheduled follow-up or recurring check"
        in HUB_RUNTIME_GUIDANCE
    )
    assert "queue behind active turns or Goals" in HUB_RUNTIME_GUIDANCE
    assert "immediate queued message to an existing Chat (no schedule)" in HUB_RUNTIME_GUIDANCE
    assert "--call-id" in HUB_RUNTIME_GUIDANCE
    assert "--interval <seconds>" not in HUB_RUNTIME_GUIDANCE
    assert "plain Terminal sessions, not this Chat" in HUB_RUNTIME_GUIDANCE
    assert "not every turn" in HUB_RUNTIME_GUIDANCE
    assert "cite the exact quote" in HUB_RUNTIME_GUIDANCE
    assert "Do not invent corrections" in HUB_RUNTIME_GUIDANCE
    assert "`claude-hub task context`" in HUB_RUNTIME_GUIDANCE


def test_execution_discipline_covers_top_bottlenecks_across_hub_dot_and_goals() -> None:
    from claude_hub.models.goal_run import GoalRun, GoalRunStatus
    from claude_hub.services.dot.prompts import TURN_RULES
    from claude_hub.services.goal_run.prompts import build_continuation_prompt

    # 1. HUB_RUNTIME_GUIDANCE & SUBAGENT_HUB_RUNTIME_GUIDANCE carry all 4 discipline rules
    for guidance in (HUB_RUNTIME_GUIDANCE, SUBAGENT_HUB_RUNTIME_GUIDANCE):
        assert "no long sync `sleep`/`while` polling" in guidance
        assert "--delay 5m" in guidance
        assert "batch independent reads/checks in one call" in guidance
        assert ">15m work prefer durable background subagents" in guidance
        assert "DATA[name]" in guidance
    assert "block in `agent result`" in HUB_RUNTIME_GUIDANCE
    assert "agent run" not in SUBAGENT_HUB_RUNTIME_GUIDANCE

    # 2. Dot TURN_RULES teaches async scheduling/batching/DATA[name] without forbidden "Never poll"
    assert "--delay 5m" in TURN_RULES
    assert "Batch independent read-only" in TURN_RULES
    assert "Delegate long or many-step work to Hub Tasks" in TURN_RULES
    assert "DATA[name]" in TURN_RULES
    assert "Never poll" not in TURN_RULES

    # 3. Goal continuation prompt includes non-blocking discipline too
    goal = GoalRun(
        tab_id="tab-1",
        objective="Ship analytics SWR and bottleneck fixes",
        status=GoalRunStatus.ACTIVE,
    )
    cont_prompt = build_continuation_prompt(goal)
    assert "--delay 5m" in cont_prompt
    assert "DATA[name]" in cont_prompt
