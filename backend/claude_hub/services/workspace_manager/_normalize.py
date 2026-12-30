"""Model normalizers for persisted workspace items."""

from ._base import _WorkspaceManagerBase
from ._constants import *  # noqa: F401,F403


class _NormalizeMixin(_WorkspaceManagerBase):
    def _normalize_workspace_item(self, item: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(item)
        normalized.pop("agent_session_id", None)
        normalized.setdefault("dispatcher_session_id", None)
        normalized.setdefault("target", ExecutionTarget.LOCAL.value)
        normalized.setdefault("remote_profile_id", None)
        normalized.setdefault("remote_cwd", None)
        normalized.setdefault("remote_reconnect", True)
        # Legacy resident mailbox fields: read only at migration entry; never canonical.
        normalized.pop("resident_consumer_key", None)
        normalized.pop("resident_ack_sequence", None)
        return normalized

    def _workspace_index_item(self, workspace: Workspace) -> dict[str, Any]:
        """Serialize workspace index row without canonical resident mailbox fields."""

        payload = workspace.model_dump(mode="json")
        payload.pop("resident_consumer_key", None)
        payload.pop("resident_ack_sequence", None)
        return payload

    def _normalize_task_item(self, item: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(item)
        if normalized.get("status") == "assigned":
            normalized["status"] = WorkspaceTaskStatus.QUEUED.value
            normalized.setdefault("queued_at", normalized.get("updated_at"))
        if normalized.get("task_mode") not in {"direct", "reviewed", "autonomous", "subagent"}:
            normalized["task_mode"] = WorkspaceTaskMode.REVIEWED.value
        if normalized.get("recipe") not in {recipe.value for recipe in WorkspaceTaskRecipe}:
            normalized["recipe"] = WorkspaceTaskRecipe.STANDARD.value
        raw_demand_id = normalized.get("infowall_demand_id")
        normalized["infowall_demand_id"] = (
            raw_demand_id.strip()
            if isinstance(raw_demand_id, str) and raw_demand_id.strip()
            else None
        )
        normalized["auto_worktree"] = bool(normalized.get("auto_worktree", False))
        normalized["auto_push_remote"] = bool(normalized.get("auto_push_remote", False))
        raw_auto_accept = normalized.get("auto_accept_on_pass")
        normalized["auto_accept_on_pass"] = (
            raw_auto_accept if isinstance(raw_auto_accept, bool) else None
        )
        normalized.setdefault("worktree_path", None)
        normalized.setdefault("worktree_branch", None)
        raw_subagent_id = normalized.get("subagent_id")
        normalized["subagent_id"] = (
            raw_subagent_id.strip()
            if isinstance(raw_subagent_id, str) and raw_subagent_id.strip()
            else None
        )
        normalized.setdefault("remote_pushed_ref", None)
        normalized.setdefault("remote_push_error", None)
        normalized.setdefault("infowall_synced_at", None)
        if normalized.get("execution_complexity") not in {"auto", "simple", "complex"}:
            normalized["execution_complexity"] = WorkspaceTaskExecutionComplexity.AUTO.value
        if normalized.get("origin") not in {"human", "resident"}:
            normalized["origin"] = WorkspaceTaskOrigin.HUMAN.value
        normalized.setdefault("related_task_id", None)
        normalized.setdefault("parent_task_id", None)
        task_id = str(normalized.get("id") or "")
        if not normalized.get("parent_task_id"):
            normalized["parent_task_id"] = None
            if task_id:
                normalized.setdefault("root_task_id", task_id)
                normalized.setdefault("path", task_id)
        normalized.setdefault("root_task_id", normalized.get("root_task_id") or task_id or None)
        normalized.setdefault("path", normalized.get("path") or task_id or "")
        normalized.setdefault("consumer_ack_sequence", 0)
        normalized.setdefault("attachments", [])
        normalized["review_profiles"] = self._normalize_review_profiles(
            normalized.get("review_profiles")
        )
        normalized.setdefault("clear_context", None)
        normalized.setdefault("effort", None)
        normalized.setdefault("dispatch_reason", None)
        normalized.setdefault("dispatch_pending", False)
        normalized.setdefault("system_internal", False)
        normalized.setdefault("internal_kind", None)
        raw_agent_tag = normalized.get("agent_tag")
        if raw_agent_tag is None:
            normalized.setdefault("agent_tag", None)
        elif isinstance(raw_agent_tag, str):
            try:
                normalized["agent_tag"] = normalize_agent_tag(raw_agent_tag, allow_clear=True)
            except ValueError:
                normalized["agent_tag"] = None
        else:
            normalized["agent_tag"] = None
        normalized["feedback_lesson_ids"] = self._normalize_string_list(
            normalized.get("feedback_lesson_ids")
        )
        normalized.setdefault("review_session_id", None)
        normalized.setdefault("review_attempts", 0)
        # Review-cycle ordinals. Derive from existing verdict state so tasks
        # persisted before this field existed still judge correctly: a parked
        # task (verdict present) migrates to 1/1 so stale echoes suppress, while
        # an in-flight task (no verdict) migrates to 1/0 so a live resubmit still
        # dispatches a reviewer.
        has_verdict = normalized.get("review_completed_at") is not None
        normalized.setdefault("reviewed_cycle", 1 if has_verdict else 0)
        normalized.setdefault("review_cycle", max(1, normalized["reviewed_cycle"]))
        if has_verdict:
            review_cycle = int(normalized["review_cycle"])
            reviewed_cycle = int(normalized["reviewed_cycle"])
            if reviewed_cycle < review_cycle:
                # Production seq4 root cause: persisted reviewed_cycle=0 with a
                # verdict timestamp bypasses the reaper's sealed-round guard on
                # cold load because setdefault does not repair explicit zeros.
                normalized["reviewed_cycle"] = review_cycle
        normalized.setdefault("review_requested_at", None)
        normalized.setdefault("review_completed_at", None)
        normalized.setdefault("review_skipped_at", None)
        normalized.setdefault("review_skip_reason", None)
        normalized.setdefault("human_acceptance_requested_at", None)
        normalized.setdefault("human_accepted_at", None)
        normalized.setdefault("queued_at", None)
        normalized.setdefault("started_at", None)
        normalized.setdefault("reviewed_at", None)
        normalized.setdefault("completed_at", None)
        normalized.setdefault("timeout_seconds", None)
        normalized.setdefault("failure_reason", None)
        normalized.setdefault("failed_at", None)
        normalized.setdefault("closed_reason", None)
        normalized.setdefault("archive_closure", None)
        if normalized.get("closed_reason") not in {
            "accepted",
            "completed",
            "chat_archived",
            "mr_merged",
            "auto_accepted_on_review_pass",
        }:
            normalized["closed_reason"] = None
        if not isinstance(normalized.get("archive_closure"), dict):
            normalized["archive_closure"] = None
        normalized.setdefault("goal", None)
        normalized["done_when"] = self._normalize_string_list(normalized.get("done_when"))
        normalized["out_of_scope"] = self._normalize_string_list(normalized.get("out_of_scope"))
        normalized["goal_packet"] = self._normalize_goal_packet(normalized.get("goal_packet"))
        normalized["autonomy_policy"] = self._normalize_autonomy_policy(
            normalized.get("autonomy_policy"),
            task_mode=normalized["task_mode"],
        )
        normalized["autonomous_run"] = self._normalize_autonomous_run(
            normalized.get("autonomous_run"),
            task_id=normalized.get("id"),
            task_mode=normalized["task_mode"],
            policy=normalized["autonomy_policy"],
        )
        normalized.setdefault("execution_control", "workspace")
        if normalized["execution_control"] == "initiator":
            forbidden = (
                "session_id",
                "review_session_id",
                "dispatch_pending",
                "pending_call_ids",
                "processing_call_ids",
                "uncertain_call_ids",
                "system_internal",
                "internal_kind",
            )
            if any(normalized.get(key) for key in forbidden):
                raise ValueError("initiator task contains managed execution state")
            if normalized.get("status") in {"queued", "review"}:
                raise ValueError("initiator task contains managed lifecycle status")
            digest = normalized.get("reporter_key_hash")
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(char not in "0123456789abcdef" for char in digest)
            ):
                raise ValueError("initiator task has no valid reporter credential")
            normalized["autonomous_run"] = None
            activity = normalized.get("runtime_observation")
            if isinstance(activity, dict) and activity.get("status") == "active":
                normalized["runtime_observation"] = {
                    **activity,
                    "status": "unknown",
                    "detail": "observation predates server restart",
                }
        return normalized

    def _normalize_report_item(self, item: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(item)
        normalized["acceptance_check"] = self._normalize_acceptance_check(
            normalized.get("acceptance_check")
        )
        normalized["review_profiles"] = self._normalize_review_profiles(
            normalized.get("review_profiles")
        )
        normalized["profile_results"] = self._normalize_review_profile_results(
            normalized.get("profile_results")
        )
        normalized["artifact_refs"] = self._normalize_string_list(normalized.get("artifact_refs"))
        if not isinstance(normalized.get("confidence"), (int, float)):
            normalized["confidence"] = None
        normalized["requires_human_judgment"] = bool(
            normalized.get("requires_human_judgment", False)
        )
        normalized["requires_human_decision"] = bool(
            normalized.get("requires_human_decision", False)
        )
        normalized["evaluation_report"] = self._normalize_evaluation_report(
            normalized.get("evaluation_report"),
            task_id=normalized.get("task_id"),
            session_id=normalized.get("session_id"),
        )
        # Legacy reports have no stamped cycle; default 0 so they rank below any
        # post-migration round (reviewed_cycle starts at >=1 once a verdict lands).
        normalized.setdefault("review_cycle", 0)
        return normalized

    def _normalize_goal_packet(self, value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        objective = value.get("objective")
        if not isinstance(objective, str) or not objective.strip():
            return None
        normalized = dict(value)
        normalized["objective"] = objective.strip()
        for field in (
            "acceptance_criteria",
            "validation_plan",
            "assumptions",
            "out_of_scope",
            "handoff_requirements",
        ):
            items = normalized.get(field)
            if isinstance(items, list):
                normalized[field] = [str(item) for item in items if str(item).strip()]
            elif isinstance(items, str) and items.strip():
                normalized[field] = [items.strip()]
            else:
                normalized[field] = []
        normalized.setdefault("source", "agent_generated")
        if normalized.get("status") not in {status.value for status in GoalPacketStatus}:
            normalized["status"] = "draft"
        normalized.setdefault("created_at", None)
        normalized.setdefault("updated_at", None)
        return normalized

    def _normalize_autonomy_policy(
        self,
        value: Any,
        *,
        task_mode: str,
    ) -> dict[str, Any] | None:
        if task_mode != WorkspaceTaskMode.AUTONOMOUS.value:
            return None
        if not isinstance(value, dict):
            return AutonomyPolicy().model_dump(mode="json")
        normalized = dict(value)
        max_iterations = normalized.get("max_iterations", 3)
        if not isinstance(max_iterations, int) or max_iterations < 1:
            normalized["max_iterations"] = 3
        if normalized.get("evaluation_strictness") not in {"lenient", "balanced", "strict"}:
            normalized["evaluation_strictness"] = "balanced"
        normalized.setdefault("allow_web_research", False)
        normalized.setdefault("require_artifact_review", False)
        normalized["review_profiles"] = self._normalize_review_profiles(
            normalized.get("review_profiles")
        )
        if normalized.get("human_checkpoint_policy") not in {
            "final_only",
            "after_rubric",
            "every_iteration",
        }:
            normalized["human_checkpoint_policy"] = "final_only"
        allowed = normalized.get("allowed_agent_types")
        normalized["allowed_agent_types"] = allowed if isinstance(allowed, list) else []
        normalized.setdefault("stop_on_repeated_failure", True)
        return normalized

    def _normalize_evaluation_report(
        self,
        value: Any,
        *,
        task_id: str | None,
        session_id: str | None,
    ) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        normalized = dict(value)
        normalized.setdefault("id", str(uuid.uuid4()))
        normalized.setdefault("run_id", None)
        normalized.setdefault("task_id", task_id)
        normalized.setdefault("iteration", 1)
        normalized.setdefault("evaluator_session_id", session_id)
        if normalized.get("decision") not in {"pass", "revise", "needs_input", "fail", "escalate"}:
            normalized["decision"] = "needs_input"
        for field in ("criterion_results", "blocking_issues", "suggested_fixes"):
            if not isinstance(normalized.get(field), list):
                normalized[field] = []
        normalized["profile_results"] = self._normalize_review_profile_results(
            normalized.get("profile_results")
        )
        normalized["artifact_refs"] = self._normalize_string_list(normalized.get("artifact_refs"))
        normalized.setdefault("overall_score", None)
        normalized.setdefault("validation_reviewed", None)
        normalized.setdefault("risks", None)
        if not isinstance(normalized.get("confidence"), (int, float)):
            normalized["confidence"] = None
        normalized["requires_human_judgment"] = bool(
            normalized.get("requires_human_judgment", False)
        )
        normalized.setdefault("created_at", None)
        return normalized

    def _normalize_autonomous_run(
        self,
        value: Any,
        *,
        task_id: str | None,
        task_mode: str,
        policy: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if task_mode != WorkspaceTaskMode.AUTONOMOUS.value:
            return None
        max_iterations_value = (policy or {}).get("max_iterations") or 3
        max_iterations = max_iterations_value if isinstance(max_iterations_value, int) else 3
        if not isinstance(value, dict):
            return self._default_autonomous_run(task_id, max_iterations).model_dump(mode="json")
        normalized = dict(value)
        normalized.setdefault("id", str(uuid.uuid4()))
        normalized.setdefault("task_id", task_id)
        if normalized.get("phase") not in {phase.value for phase in AutonomousRunPhase}:
            normalized["phase"] = AutonomousRunPhase.INTAKE.value
        if not isinstance(normalized.get("iteration"), int) or normalized["iteration"] < 1:
            normalized["iteration"] = 1
        if (
            not isinstance(normalized.get("max_iterations"), int)
            or normalized["max_iterations"] < 1
        ):
            normalized["max_iterations"] = max_iterations
        normalized.setdefault("status_summary", "Intake")
        if not isinstance(normalized.get("active_session_ids"), list):
            normalized["active_session_ids"] = []
        normalized.setdefault("pass_threshold", 0.8)
        normalized.setdefault("current_score", None)
        normalized.setdefault("next_action", "Derive Goal Packet and begin work")
        normalized.setdefault("paused_at", None)
        normalized.setdefault("exhausted_at", None)
        normalized.setdefault("completed_at", None)
        if not isinstance(normalized.get("rubric"), list):
            normalized["rubric"] = []
        evaluation_reports = normalized.get("evaluation_reports", [])
        if not isinstance(evaluation_reports, list):
            evaluation_reports = []
        normalized["evaluation_reports"] = [
            item
            for item in (
                self._normalize_evaluation_report(
                    item,
                    task_id=task_id,
                    session_id=item.get("evaluator_session_id") if isinstance(item, dict) else None,
                )
                for item in evaluation_reports
            )
            if item is not None
        ]
        if not isinstance(normalized.get("iterations"), list):
            normalized["iterations"] = []
        return normalized

    def _default_autonomous_run(
        self,
        task_id: str | None,
        max_iterations: int = 3,
    ) -> AutonomousRun:
        return AutonomousRun(
            id=str(uuid.uuid4()),
            task_id=task_id,
            max_iterations=max_iterations,
            status_summary="Intake",
            next_action="Derive Goal Packet and begin work",
        )

    def _normalize_acceptance_check(self, value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            return []
        normalized: list[dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            criterion = item.get("criterion")
            evidence = item.get("evidence")
            if not isinstance(criterion, str) or not criterion.strip():
                continue
            if not isinstance(evidence, str) or not evidence.strip():
                evidence = "No evidence provided."
            status = item.get("status", "not_checked")
            if status not in {"passed", "failed", "partial", "not_checked"}:
                status = "not_checked"
            normalized.append(
                {
                    "criterion": criterion.strip(),
                    "status": status,
                    "evidence": evidence.strip(),
                }
            )
        return normalized

    def _normalize_string_list(self, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        return [str(item).strip() for item in value if str(item).strip()]

    def _normalize_review_profiles(self, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        profiles: list[str] = []
        allowed = {profile.value for profile in ReviewProfile}
        for item in value:
            profile = item.value if isinstance(item, ReviewProfile) else str(item)
            if profile in allowed and profile not in profiles:
                profiles.append(profile)
        return profiles

    def _normalize_review_profile_results(self, value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            return []
        results: list[dict[str, Any]] = []
        allowed_profiles = {profile.value for profile in ReviewProfile}
        allowed_statuses = {"passed", "failed", "partial", "not_checked"}
        for item in value:
            if not isinstance(item, dict):
                continue
            profile = item.get("profile")
            if isinstance(profile, ReviewProfile):
                profile = profile.value
            if profile not in allowed_profiles:
                continue
            status = item.get("status", "not_checked")
            if status not in allowed_statuses:
                status = "not_checked"
            results.append(
                {
                    "profile": profile,
                    "status": status,
                    "evidence": str(item.get("evidence") or "").strip(),
                    "blocking_findings": self._normalize_string_list(item.get("blocking_findings")),
                    "non_blocking_findings": self._normalize_string_list(
                        item.get("non_blocking_findings")
                    ),
                }
            )
        return results

    def _normalize_session_item(self, item: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(item)
        if normalized.get("role") == WorkspaceSessionRole.WORKER.value:
            normalized["role"] = WorkspaceSessionRole.ORCHESTRATOR.value
        normalized.setdefault("runtime_status", self._runtime_from_managed_status(normalized))
        normalized.setdefault("current_task_id", normalized.get("task_id"))
        normalized.setdefault("queued_count", 0)
        normalized.setdefault(
            "target",
            (
                ExecutionTarget.REMOTE.value
                if normalized.get("remote_forward_port")
                else ExecutionTarget.LOCAL.value
            ),
        )
        normalized.setdefault("remote_profile_id", None)
        normalized.setdefault("remote_cwd", None)
        normalized.setdefault("remote_reconnect", True)
        normalized.setdefault("solo_mode", True)
        normalized.setdefault("ephemeral", False)
        normalized.setdefault("caller_owned_ephemeral", False)
        normalized.setdefault("remote_forward_port", None)
        normalized.setdefault("auto_continue_task_id", None)
        normalized.setdefault("auto_continue_attempts", 0)
        normalized.setdefault("last_auto_continue_at", None)
        normalized.setdefault("hard_recovery_task_id", None)
        normalized.setdefault("hard_recovery_attempts", 0)
        normalized.setdefault("last_hard_recovery_at", None)
        normalized.setdefault("prompt_retry_task_id", None)
        normalized.setdefault("prompt_retry_attempted_at", None)
        normalized.setdefault("last_review_task_id", None)
        # Missing historical fields retain Terminal behavior; an explicitly
        # persisted Chat must not restart as a provider TUI.
        if normalized.get("session_kind") not in {
            SessionKind.TERMINAL.value,
            SessionKind.CHAT.value,
        }:
            normalized["session_kind"] = SessionKind.TERMINAL.value
        normalized.setdefault("archived", False)
        normalized.setdefault("archived_at", None)
        normalized.setdefault("archive_provider_fenced", False)
        normalized.setdefault("chat_paused", False)
        normalized["chat_mode"] = "default"
        return normalized

    def _runtime_from_managed_status(self, item: dict[str, Any]) -> str:
        status = item.get("status")
        if status == ManagedSessionStatus.WORKING.value:
            return AgentRuntimeStatus.WORKING.value
        if status == ManagedSessionStatus.NEEDS_INPUT.value:
            return AgentRuntimeStatus.ATTENTION.value
        if status == ManagedSessionStatus.STOPPED.value:
            return AgentRuntimeStatus.OFFLINE.value
        return AgentRuntimeStatus.IDLE.value
