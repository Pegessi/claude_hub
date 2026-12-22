"""Prompt builders split from the compatibility mixin."""

from claude_hub.services.dot.context import recall_worker_preferences
from claude_hub.services.evo_topic import (
    DEFAULT_EVO_TOPIC_SNAPSHOT_MAX_CHARS,
    DEFAULT_EVO_TOPIC_TIMEOUT_SECONDS,
    fetch_evo_topic_snapshot,
)
from claude_hub.services.task_dependencies import task_dependency_blockers

from .._constants import *  # noqa: F401,F403
from .bootstrap import _BootstrapPromptsMixin


class _AssignmentPromptsMixin(_BootstrapPromptsMixin):
    def _evo_topic_snapshot_block(
        self,
        workspace: Workspace,
        task: WorkspaceTask,
        session: ManagedSession,
    ) -> str:
        """Return a masked, one-shot evo_workspace topic snapshot block for task startup."""
        if workspace.target != ExecutionTarget.LOCAL:
            return ""
        resolved_cwd = task.worktree_path or task.cwd or session.workspace_path or workspace.path
        if not resolved_cwd:
            return ""
        snapshot = fetch_evo_topic_snapshot(
            resolved_cwd,
            max_chars=DEFAULT_EVO_TOPIC_SNAPSHOT_MAX_CHARS,
            timeout_seconds=DEFAULT_EVO_TOPIC_TIMEOUT_SECONDS,
            workspace=workspace,
            workspaces=getattr(self, "workspaces", None),
        )
        return f"{snapshot}\n\n" if snapshot else ""

    def _build_task_assignment_prompt(
        self,
        workspace: Workspace,
        task: WorkspaceTask,
        session: ManagedSession,
        *,
        lesson_context: list[dict[str, Any]] | None = None,
        topic_snapshot: str | None = None,
    ) -> str:
        if task.task_mode == WorkspaceTaskMode.SUBAGENT:
            return self._build_subagent_assignment_prompt(
                workspace,
                task,
                session,
                lesson_context=lesson_context,
                topic_snapshot=topic_snapshot,
            )
        clear_note = (
            "This task is unrelated to prior work. Treat prior conversation context as stale.\n\n"
            if task.clear_context
            else ""
        )
        failure_note = (
            f"This task previously failed. Previous failure reason: {task.failure_reason}\n\n"
            if task.failure_reason
            else ""
        )
        attachment_note = (
            f"{self._attachment_prompt_block(task.attachments)}\n\n" if task.attachments else ""
        )
        lesson_context_block = self._lesson_context_block_from_payload(
            (
                lesson_context
                if lesson_context is not None
                else self._lesson_context_payload(workspace, f"{task.title}\n{task.prompt}")
            ),
            workspace_id=workspace.id,
        )
        worker_pref_block = recall_worker_preferences(
            workspace.id,
            workspace.name,
            f"{task.title}\n{task.prompt}",
            writable=task.recipe != WorkspaceTaskRecipe.TRIAGE_DIAGNOSE,
        )
        evo_topic_block = (
            topic_snapshot
            if topic_snapshot is not None
            else self._evo_topic_snapshot_block(workspace, task, session)
        )
        assignment_attempt = max(task.dispatch_attempt, 1)
        started_call_id = self._report_prompt_call_id(
            task.id, "started", attempt=assignment_attempt
        )
        explicit_gp_gate = (
            task.goal_packet is not None
            and task.goal_packet.status == GoalPacketStatus.PENDING_REVIEW
        )
        criteria = task.done_when or (
            task.goal_packet.acceptance_criteria if task.goal_packet else []
        )
        boundaries = task.out_of_scope or (
            task.goal_packet.out_of_scope if task.goal_packet else []
        )
        objective = task.goal or (task.goal_packet.objective if task.goal_packet else task.title)
        contract = f"Goal: {objective}\n"
        if criteria:
            contract += "Done when:\n" + "".join(f"- {item}\n" for item in criteria)
            contract += "On completion, attach verification evidence for each criterion.\n"
        elif explicit_gp_gate:
            contract += "Include brief acceptance criteria when reporting the supplied plan.\n"
        else:
            contract += (
                "In your first working report, list brief acceptance criteria in message; "
                "do not pause for approval, continue implementation immediately.\n"
            )
        if boundaries:
            contract += "Out of scope:\n" + "".join(f"- {item}\n" for item in boundaries)
        if explicit_gp_gate:
            workflow = (
                "The caller explicitly requested Goal Packet approval. Post a working report "
                "for the supplied plan, then stop and wait for reviewer feedback. Begin substantive "
                "implementation only after the backend continues this task after review_passed.\n\n"
            )
        else:
            workflow = "Start implementation directly using this contract; no separate plan approval round.\n\n"
        return (
            "New workspace task assigned.\n\n"
            f"Workspace: {workspace.name}\nTask ID: {task.id}\nTask title: {task.title}\n"
            f"Task mode: {task.task_mode.value}\nTask recipe: {task.recipe.value}\n"
            f"Task execution complexity: {task.execution_complexity.value}\n"
            f"{self._session_environment_lines(workspace, session)}\n"
            f"{self._workspace_state_summary_block(workspace)}\n"
            f"{self._task_state_line(task)}\n"
            f"Dispatch reason: {task.dispatch_reason or 'not specified'}\n\n"
            f"{clear_note}{failure_note}Task description:\n{task.prompt}\n\n"
            f"{attachment_note}{lesson_context_block}{worker_pref_block}{evo_topic_block}{contract}\n"
            f"{self._recipe_assignment_block(workspace, task, session)}"
            f"{self._execution_complexity_assignment_block(task)}"
            f"{self._autonomous_assignment_block(task, session.agent_type)}"
            f"{self._task_context_contract_block()}"
            f"{workflow}"
            "Check Git status and existing changes before editing; preserve unrelated work.\n\n"
            "Report lifecycle: started -> working (as needed) -> completed/ready_for_review; use "
            "blocked/needs_input only for a real blocker. Human acceptance closes the task. Final "
            "reports include changed_files, validation (cwd, base/head, commands and results), risks "
            "and acceptance_check per criterion. Choose review_decision=request unless the work is "
            "trivial or analysis-only (then skip with review_reason); the backend may still require "
            "review. Every report needs a stable non-empty call_id, reused only when retrying the "
            "same report, and lists processed followup call_ids in acked_call_ids (dispatch is "
            "auto-ACKed).\n\n"
            "Report (CLI):\n"
            f"claude-hub session report {session.id} --task-id {task.id} --state started "
            f'--message "Started" --call-id "{started_call_id}"\n'
            "Fallback JSON endpoint (same fields):\n"
            f"{INTERNAL_API_CURL} -X POST {self._report_base_url(session)}/api/workspaces/sessions/{session.id}/reports "
            "-H 'Content-Type: application/json' "
            f'-d \'{{"task_id":"{task.id}","state":"started",'
            f'"call_id":"{started_call_id}","message":"Started"}}\'\n'
        )

    def _build_subagent_assignment_prompt(
        self,
        workspace: Workspace,
        task: WorkspaceTask,
        session: ManagedSession,
        *,
        lesson_context: list[dict[str, Any]] | None = None,
        topic_snapshot: str | None = None,
    ) -> str:
        """Minimal assignment prompt for subagent mode.

        Subagent tasks are delegated by another agent that handles orchestration
        and result judgment. The worker only needs to execute and report — no
        Goal Packet, no bilingual messages, no review_decision.
        """
        clear_note = (
            "This task is unrelated to prior work. Treat prior conversation context as stale.\n\n"
            if task.clear_context
            else ""
        )
        failure_note = (
            f"This task previously failed. Previous failure reason: {task.failure_reason}\n\n"
            if task.failure_reason
            else ""
        )
        attachment_note = (
            f"{self._attachment_prompt_block(task.attachments)}\n\n" if task.attachments else ""
        )
        lesson_context_block = self._lesson_context_block_from_payload(
            (
                lesson_context
                if lesson_context is not None
                else self._lesson_context_payload(workspace, f"{task.title}\n{task.prompt}")
            ),
            workspace_id=workspace.id,
        )
        worker_pref_block = recall_worker_preferences(
            workspace.id,
            workspace.name,
            f"{task.title}\n{task.prompt}",
            writable=task.recipe != WorkspaceTaskRecipe.TRIAGE_DIAGNOSE,
        )
        evo_topic_block = (
            topic_snapshot
            if topic_snapshot is not None
            else self._evo_topic_snapshot_block(workspace, task, session)
        )
        assignment_attempt = max(task.dispatch_attempt, 1)
        started_call_id = self._report_prompt_call_id(
            task.id, "started", attempt=assignment_attempt
        )
        recipe_block = self._recipe_assignment_block(workspace, task, session)
        return (
            "New workspace task assigned (subagent mode).\n\n"
            f"Workspace: {workspace.name}\n"
            f"Task ID: {task.id}\n"
            f"Task title: {task.title}\n"
            f"Task recipe: {task.recipe.value}\n"
            f"{self._session_environment_lines(workspace, session)}\n"
            f"{self._workspace_state_summary_block(workspace)}\n"
            f"{clear_note}"
            f"{failure_note}"
            f"Task description:\n{task.prompt}\n\n"
            f"{attachment_note}"
            f"{lesson_context_block}"
            f"{worker_pref_block}"
            f"{evo_topic_block}"
            f"{recipe_block}"
            "You are a sub-agent executing a task delegated by another agent.\n"
            "The caller owns acceptance and any required review; no separate Goal Packet or bilingual "
            "messages are required here. Work only within the delegated inputs, scope and ownership. "
            "Stop and report missing inputs, an ownership conflict, exhausted budget, or a step beyond "
            "the stated stop_condition. Do not silently broaden the task.\n\n"
            f"{self._task_context_contract_block()}"
            "Check Git status and existing changes before editing.\n\n"
            "Report states: started -> working (as you progress) -> completed when done. If you cannot "
            "proceed (missing info, blocked dependency), report state=blocked or needs_input with a "
            "message explaining what you need; your caller sends a followup, so process it and include "
            "its call_id in acked_call_ids.\n\n"
            "Every report needs a stable non-empty call_id (e.g. "
            f"`{task.id}-<state>-<n>`, reused only when resubmitting the same report; ACK processed "
            "call_ids in acked_call_ids and never list the auto-ACKed dispatch id). On completion "
            "include validation (cwd, base/head, commands and results or why not run), evidence paths, "
            "risks/unverified criteria and the next action for your caller.\n\n"
            "Report example:\n"
            f"claude-hub session report {session.id} --task-id {task.id} --state started "
            f'--message "Started" --call-id "{started_call_id}"\n'
            "Fallback JSON endpoint (same fields):\n"
            f"{INTERNAL_API_CURL} -X POST {self._report_base_url(session)}/api/workspaces/sessions/{session.id}/reports "
            "-H 'Content-Type: application/json' "
            f'-d \'{{"task_id":"{task.id}","state":"started",'
            f'"call_id":"{started_call_id}",'
            '"message":"Started"}\'\n'
        )

    def _task_state_line(self, task: WorkspaceTask) -> str:
        """Inline this task's own coordination state so a Step-1 CLI lookup is optional.

        The workspace summary covers other tasks; a worker also needs its own
        blockers, review round and uncertain deliveries before its first action.
        """
        bits = [f"status={task.status.value}", f"review_cycle={task.review_cycle}"]
        blockers = task_dependency_blockers(self.tasks, task)
        if blockers:
            bits.append("blockers=" + "; ".join(blockers)[:200])
        if task.uncertain_call_ids:
            bits.append(
                f"uncertain_call_ids={len(task.uncertain_call_ids)} "
                "(inspect delivery; do not resend blindly)"
            )
        return "Task state: " + ", ".join(bits) + "\n"

    def _recipe_assignment_block(
        self,
        workspace: Workspace,
        task: WorkspaceTask,
        session: ManagedSession,
    ) -> str:
        demand_line = (
            f"Linked InfoWall demand ID: {task.infowall_demand_id}\n"
            if task.infowall_demand_id
            else ""
        )
        if task.recipe == WorkspaceTaskRecipe.TRIAGE_DIAGNOSE:
            return (
                "Pipeline recipe: triage_diagnose (Read-Only Diagnosis & Evidence Verification)\n"
                f"{demand_line}"
                "- Perform read-only investigation only: do NOT modify repository code or push branches.\n"
                "- Verify logs, MRs, stack traces, or metrics against the real codebase/system.\n"
                "- In your final `completed` report `message`, include: (1) verified root cause & concrete "
                "evidence, (2) recommended next action, and (3) a copy-paste reply draft.\n\n"
            )
        if task.recipe == WorkspaceTaskRecipe.SPEC_IMPLEMENT_REVIEW:
            if task.worktree_path:
                location = (
                    f"- Assigned isolated worktree: {task.worktree_path} (branch: {task.worktree_branch}). "
                    "NEVER edit the primary main checkout. Commit verified changes on the feature branch.\n"
                )
            else:
                location = (
                    f"- Working directory: {session.workspace_path or workspace.path}. "
                    "For Git work, use an isolated feature branch/worktree; for non-Git work, "
                    "verify and report the resulting files in place.\n"
                )
            push_note = (
                "- After independent review passes, the Hub will push the feature branch to origin.\n"
                if task.auto_push_remote
                else "- Automatic remote push is disabled; do not push without explicit authorization.\n"
            )
            return (
                "Pipeline recipe: spec_implement_review (Implementation & Independent Review)\n"
                f"{demand_line}{location}"
                '- Run local verification and submit completed with review_decision="request".\n'
                f"{push_note}\n"
            )
        if task.recipe == WorkspaceTaskRecipe.EVAL_AND_REPORT:
            return (
                "Pipeline recipe: eval_and_report (3-Stage Evaluation & Evidence Report)\n"
                f"{demand_line}"
                "- Stage 1 (Setup & Baseline): Verify target configuration, dataset/checkpoint inputs, and baseline metrics.\n"
                "- Stage 2 (Execution & Collection): Run the evaluation/benchmark/experiment and capture reproducible logs and quantitative results.\n"
                "- Stage 3 (Structured Report Handoff): Synthesize metric comparisons, canonical URLs/artifact paths, and residual risks in your final report.\n\n"
            )
        if demand_line:
            return f"{demand_line}\n"
        return ""

    def _lesson_context_payload(self, workspace: Workspace, query: str) -> list[dict[str, Any]]:
        return self._feedback_store().lesson_context_payload(
            workspace.id,
            query,
        )

    def _lesson_context_block(
        self,
        workspace: Workspace,
        query: str,
        *,
        role: str = "worker",
    ) -> str:
        return self._lesson_context_block_from_payload(
            self._lesson_context_payload(workspace, query),
            workspace_id=workspace.id,
            role=role,
        )

    def _lesson_context_block_from_payload(
        self,
        lessons: list[dict[str, Any]] | None,
        *,
        workspace_id: str | None = None,
        role: str = "worker",
    ) -> str:
        from claude_hub.services.feedback.common import render_inline_lessons_block

        return render_inline_lessons_block(
            lessons,
            workspace_id=workspace_id,
            role=role,
        )

    def _record_inlined_lesson_hits(
        self,
        task: WorkspaceTask,
        lesson_context: list[dict[str, Any]] | None,
        *,
        now: datetime | None = None,
    ) -> list[str]:
        from claude_hub.services.feedback.common import INLINE_LESSONS_MAX_COUNT

        if not lesson_context or not isinstance(lesson_context, list):
            return []
        lesson_ids: list[str] = []
        for item in lesson_context:
            if not isinstance(item, dict):
                continue
            lid = str(item.get("id") or "").strip()
            if lid and lid not in lesson_ids:
                lesson_ids.append(lid)
            if len(lesson_ids) >= INLINE_LESSONS_MAX_COUNT:
                break
        if not lesson_ids:
            return []
        try:
            self._feedback_store().record_lesson_hit(
                task.workspace_id,
                lesson_ids,
                task_id=task.id,
                now=now or self._runtime_now(),
            )
        except Exception:
            logger.debug(
                "Skipping feedback lesson hit recording workspace_id=%s task_id=%s",
                task.workspace_id,
                task.id,
                exc_info=True,
            )
        return lesson_ids

    def _record_feedback_lesson_injection(
        self,
        *,
        task: WorkspaceTask,
        session: ManagedSession,
        lesson_ids: list[str],
        prompt_kind: str,
        created_at: datetime,
    ) -> None:
        lesson_list = ", ".join(lesson_ids)
        report = AgentReport(
            id=str(uuid.uuid4()),
            workspace_id=task.workspace_id,
            task_id=task.id,
            session_id=session.id,
            state=AgentReportState.WORKING,
            message=f"Feedback lessons injected into {prompt_kind} prompt: {lesson_list}",
            message_en=f"Feedback lessons injected into {prompt_kind} prompt: {lesson_list}",
            message_zh=f"已将 feedback lessons 注入 {prompt_kind} prompt：{lesson_list}",
            changed_files=[],
            validation=f"prompt_kind={prompt_kind}; feedback_lesson_ids=" + json.dumps(lesson_ids),
            risks=None,
            review_decision=ReviewDecision.SKIP,
            review_reason="System audit event for prompt-time feedback lesson injection.",
            risk_level="system_audit",
            review_cycle=task.review_cycle,
            created_at=created_at,
        )
        self.reports[report.id] = report

    def _record_system_task_audit(
        self,
        *,
        task: WorkspaceTask,
        message: str,
        message_zh: str,
        validation: str,
        session_id: str = "system",
        state: AgentReportState = AgentReportState.WORKING,
    ) -> None:
        report = AgentReport(
            id=str(uuid.uuid4()),
            workspace_id=task.workspace_id,
            task_id=task.id,
            session_id=session_id,
            state=state,
            message=message,
            message_en=message,
            message_zh=message_zh,
            changed_files=[],
            validation=validation,
            risks=None,
            review_decision=ReviewDecision.SKIP,
            review_reason="System audit event for an internal workspace task.",
            risk_level="system_audit",
            review_cycle=task.review_cycle,
            created_at=self._runtime_now(),
        )
        self.reports[report.id] = report

    def _task_context_contract_block(self) -> str:
        return (
            "Context is a bounded cache: the snapshot is a generated navigation aid, not the source "
            "of truth. Confirm current Task/report records and Git status/base/head before acting; "
            "read only relevant files and evidence. Resolve conflicts against those records, not old "
            "conversation summaries, and never edit generated state to change task status.\n\n"
            "This is an already assigned workspace-controlled Task. Keep its Task ID, report through "
            "the managed report endpoint shown in this prompt, and do not switch to initiator progress "
            "or manual progress. Use Hub CLI/API controls rather than operating agent tmux sessions.\n\n"
        )

    def _execution_complexity_assignment_block(self, task: WorkspaceTask) -> str:
        if not (
            task.task_mode == WorkspaceTaskMode.AUTONOMOUS
            and task.execution_complexity == WorkspaceTaskExecutionComplexity.COMPLEX
        ):
            return ""
        if task.execution_complexity == WorkspaceTaskExecutionComplexity.SIMPLE:
            guidance = "Small task. Execute directly; delegate only a bounded need that improves the outcome."
        elif task.execution_complexity == WorkspaceTaskExecutionComplexity.COMPLEX:
            guidance = (
                "Complex task. Act as orchestrator: map dependencies, delegate independent bounded work "
                "when useful, and integrate and validate the result. Keep tightly coupled changes serial."
            )
        else:
            guidance = (
                "Auto: choose simple or complex before implementation and record the strategy and reason "
                "in goal_packet.assumptions and the first working report."
            )
        return (
            "Execution complexity guidance:\n"
            f"- Selected complexity: {task.execution_complexity.value}\n"
            f"- {guidance}\n"
            "- There is no minimum agent count: delegation must earn its coordination cost, and one writer "
            "per owned scope is the rule; parallel writers need disjoint files and isolated "
            "worktrees/resources. Keep tightly coupled changes serial. Fan out only for genuinely "
            "disjoint work (3+ files or "
            "2+ independent workstreams) and batch independent reads. Load command and process detail "
            "with `--help` or the referenced doc rather than carrying it every turn.\n\n"
        )

    def _subagent_capability_hint(self, agent_type: AgentType) -> str:
        """Use only capabilities exposed by the running CLI, without guessed flags."""
        if agent_type == AgentType.TERMINAL:
            return (
                "Terminal runtime has no native sub-agent capability. Degrade to direct execution and "
                "record the limitation; the Hub evaluator remains independent. Do NOT fabricate agents.\n"
            )
        return (
            f"{agent_type.value} runtime: use only the sub-agent tools actually available in this session. "
            "If delegation is unsupported in this runtime/version, execute serially and record the "
            "limitation in workflow.notes. Do not invent tool names, CLI flags, or agent/model claims.\n"
        )

    def _model_evidence_contract_block(self, agent_type: AgentType) -> str:
        """Model selection is a user/runtime decision, not a prompt-enforced tier."""
        return (
            f"Model/API evidence ({agent_type.value}): respect explicit user model choices; otherwise "
            "use the configured runtime default. Record the actual model/API when exposed, or "
            "model_or_api=runtime-default / unsupported:<reason>; external calls use external:<api>. "
            "Do not infer a model from role names or require a fixed provider/tier.\n\n"
        )

    def _autonomous_assignment_block(
        self,
        task: WorkspaceTask,
        agent_type: AgentType = AgentType.CLAUDE,
    ) -> str:
        if task.task_mode != WorkspaceTaskMode.AUTONOMOUS:
            return ""
        policy = task.autonomy_policy or AutonomyPolicy()
        run = task.autonomous_run
        header = (
            "Autonomous Mode V1 is enabled for this task.\n"
            f"- Max iterations: {policy.max_iterations}; strictness: {policy.evaluation_strictness.value}; "
            f"web research: {policy.allow_web_research}; artifact review: {policy.require_artifact_review}; "
            f"human checkpoints: {policy.human_checkpoint_policy.value}; current phase: "
            f"{run.phase.value if run else 'intake'}.\n"
            "- Do not self-pass; evaluator routing is mandatory. Include concrete artifacts/"
            "changed_files/validation/risks/acceptance_check. On revision address ONLY blocking "
            "issues and preserve passing work.\n\n"
        )
        contract = (
            self._orchestrator_contract_block(task, agent_type)
            if task.execution_complexity == WorkspaceTaskExecutionComplexity.COMPLEX
            else ""
        )
        return header + contract

    def _orchestrator_contract_block(
        self,
        task: WorkspaceTask,
        agent_type: AgentType,
    ) -> str:
        complexity = task.execution_complexity
        if complexity == WorkspaceTaskExecutionComplexity.SIMPLE:
            strategy = (
                "Execution (simple): implement and run mechanical checks directly. A native P-JUDGE "
                "sub-agent is optional; the independent Hub evaluator is mandatory.\n"
            )
        elif complexity == WorkspaceTaskExecutionComplexity.COMPLEX:
            strategy = (
                "Execution (complex): declare bounded roles and dependency edges in workflow.notes; "
                "delegate where isolation helps and record why tightly coupled work stays serial.\n"
            )
        else:
            strategy = (
                "Execution (auto): follow the simple/complex strategy recorded in goal_packet.assumptions; "
                "explain any change before expanding the workflow.\n"
            )
        if complexity == WorkspaceTaskExecutionComplexity.SIMPLE:
            return (
                "## Orchestrator Contract (Auto Mode)\n\n"
                f"{strategy}"
                f"{self._subagent_capability_hint(agent_type)}"
                f"{self._model_evidence_contract_block(agent_type)}"
                "If delegation becomes useful, give each delegate an owner, inputs/base/head, "
                "allowed paths and read/write scope, budget, stop_condition and evidence handoff. "
                "Keep one writer per scope and research/review read-only. Report commands and "
                "results directly; final evidence includes cwd, base/head, artifacts, unverified "
                "criteria and risks.\n\n"
            )
        return (
            "## Orchestrator Contract (Auto Mode)\n\n"
            f"{strategy}"
            "The owner integrates outputs and validates the final result. Run objective checks "
            "yourself: self-review does not replace the Hub evaluator.\n\n"
            f"{self._subagent_capability_hint(agent_type)}"
            f"{self._model_evidence_contract_block(agent_type)}"
            "Subtask envelope (every delegation): [subtask-envelope] role.id / primitive / owner / "
            "objective / success_criteria / inputs (task or report IDs, files, base/head) / depends_on "
            "/ scope (allowed_paths, writer or read-only, worktree and resource ownership) / budget / "
            "stop_condition / output_schema / return_mode: final-only. Research and review delegates "
            "are read-only; stop and report on ownership conflict, missing inputs, exhausted budget or "
            "scope creep.\n\n"
            "Evidence handoff: result, changed files/artifacts and head SHA, commands with cwd and "
            "outcomes, unverified criteria, risks, next action. Record a subagent-ledger (only for "
            "actual delegations: role.id / primitive / owner / agent / model_or_api / decision / "
            "evidence); never fabricate one. For multi-minute work post a working heartbeat with owner, "
            "elapsed time, last evidence and next action; use blocked/needs_input only when no "
            "autonomous next action remains, and name the blocker with evidence.\n\n"
        )
