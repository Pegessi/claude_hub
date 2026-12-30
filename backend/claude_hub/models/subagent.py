"""Public contracts for Hub subagents (``claude-hub agent run``).

A subagent is one native Chat tab started for another agent. Plain subagents
carry no Task or board entry; when delivery tracking, an isolated worktree,
independent blind review, or human approval is required, a subagent may bind to
or create a ``WorkspaceTask`` (``subagent.task_id`` <-> ``task.subagent_id``).
"""

from datetime import datetime, timezone
from enum import Enum
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .schema_domains.runtime import AgentType

SubagentNotifyParent = Literal["auto", "always", "never"]
SubagentParentNotifyStatus = Literal["pending", "queued", "delivered", "skipped", "failed"]
SubagentPriorityTier = Literal["primary", "lightweight"]
SubagentSalvageStepStatus = Literal["completed", "failed", "running"]

SUBAGENT_PROMPT_MAX_BYTES = 256 * 1024
# A turn starts with this budget. While it keeps producing real tool or model
# output it renews in bounded steps (see SUBAGENT_RENEWAL_*), so callers no
# longer have to guess a comfortable upper bound for a coding task.
SUBAGENT_DEFAULT_TIMEOUT_SECONDS = 45 * 60
SUBAGENT_MAX_TIMEOUT_SECONDS = 24 * 60 * 60
SUBAGENT_MAX_WAIT_SECONDS = 60.0
# Activity renewal applies to real turn budgets; sub-minute bounds stay strict
# so fast probes and tests never get silently extended.
SUBAGENT_RENEWAL_MIN_BASE_SECONDS = 60.0
# Before a turn's final deadline the adapter asks the model to wrap up once.
SUBAGENT_WINDDOWN_MIN_BASE_SECONDS = 180.0
SUBAGENT_WINDDOWN_LEAD_SECONDS = 120.0
# A timed-out subagent stays resumable for this long before its tab is archived.
SUBAGENT_TIMEOUT_RETENTION_SECONDS = 30 * 60
# Rendered salvage text attached to a timeout result and its parent wakeup.
SUBAGENT_SALVAGE_ERROR_MAX_CHARS = 3_200
SUBAGENT_SALVAGE_MAX_STEPS = 8
SUBAGENT_SALVAGE_MAX_INFLIGHT = 3
# A top-level Chat may start a subagent, and that subagent one more level.
SUBAGENT_MAX_DEPTH = 2
# Env key carried by a subagent Chat's tab; its guidance omits the `agent run` recipe.
SUBAGENT_ID_ENV = "CLAUDE_HUB_SUBAGENT_ID"
# One-line answer preview shown on the parent Chat jump card.
SUBAGENT_SUMMARY_MAX_CHARS = 280


def subagent_summary_text(final_text: Optional[str]) -> Optional[str]:
    """Collapse the last turn's answer into a bounded one-line preview."""
    if not final_text:
        return None
    text = " ".join(final_text.split())
    if not text:
        return None
    if len(text) <= SUBAGENT_SUMMARY_MAX_CHARS:
        return text
    return text[:SUBAGENT_SUMMARY_MAX_CHARS].rstrip() + "…"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def subagent_resume_hint(subagent: "Subagent", turn: Optional["SubagentTurn"]) -> Optional[str]:
    """Explain how to finish a retained timed-out turn in place, with no guessing."""
    if turn is None or subagent.closed or subagent.retain_until is None:
        return None
    if turn.status != SubagentTurnStatus.TIMEOUT:
        return None
    until = subagent.retain_until.isoformat(timespec="seconds")
    return (
        f"Resumable until {until}: run `claude-hub agent send {subagent.id} "
        '--prompt "Continue from the salvage state above and finish."` to add one '
        "follow-up turn in the same Chat, or `claude-hub agent close "
        f"{subagent.id}` to release it now."
    )


class SubagentTurnStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


TERMINAL_SUBAGENT_TURN_STATUSES = frozenset(
    {
        SubagentTurnStatus.COMPLETED,
        SubagentTurnStatus.FAILED,
        SubagentTurnStatus.TIMEOUT,
        SubagentTurnStatus.CANCELLED,
    }
)


def _nonblank(value: Optional[str]) -> Optional[str]:
    if value is not None and not value.strip():
        raise ValueError("must not be blank")
    return value


def _bounded_prompt(value: str) -> str:
    if not value.strip():
        raise ValueError("prompt must not be blank")
    if len(value.encode("utf-8")) > SUBAGENT_PROMPT_MAX_BYTES:
        raise ValueError(f"prompt exceeds {SUBAGENT_PROMPT_MAX_BYTES // 1024} KiB UTF-8")
    return value


class SubagentTurnCreate(BaseModel):
    """Follow-up turn on a kept subagent (same provider conversation)."""

    model_config = ConfigDict(extra="forbid")

    prompt: str
    notify_parent: Optional[SubagentNotifyParent] = Field(
        default=None,
        description="When to auto-notify the parent Chat via inbox: auto, always, or never.",
    )
    call_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=256,
        description="Idempotency key: the same call_id never starts a second turn.",
    )
    timeout_seconds: float = Field(
        default=SUBAGENT_DEFAULT_TIMEOUT_SECONDS, gt=0, le=SUBAGENT_MAX_TIMEOUT_SECONDS
    )

    _prompt = field_validator("prompt")(_bounded_prompt)
    _call_id = field_validator("call_id")(_nonblank)


class SubagentCreate(SubagentTurnCreate):
    """Create a subagent Chat tab and start its first turn."""

    agent_type: Optional[AgentType] = None
    tier: SubagentPriorityTier = Field(
        default="primary",
        description="Shared Subagent Priority tier (primary or lightweight) for default resolution.",
    )
    model: Optional[str] = Field(default=None, min_length=1, max_length=200)
    effort: Optional[str] = Field(default=None, min_length=1, max_length=32)
    fast: Optional[bool] = None
    cwd: Optional[str] = Field(default=None, min_length=1, max_length=4096)
    env_preset: Optional[str] = Field(default=None, min_length=1, max_length=200)
    env: Dict[str, str] = Field(default_factory=dict)
    parent_tab_id: Optional[str] = Field(default=None, min_length=1, max_length=256)
    # Who is asking (the CLI sends $CLAUDE_HUB_TAB_ID / $CLAUDE_HUB_SUBAGENT_ID
    # whatever --parent-tab-id/--no-parent say). Nesting depth is computed from
    # the caller, and a subagent caller is always the parent, so neither option
    # escapes the depth limit or the parent-retirement cascade.
    caller_tab_id: Optional[str] = Field(default=None, min_length=1, max_length=256)
    caller_subagent_id: Optional[str] = Field(default=None, min_length=1, max_length=256)
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    keep: bool = Field(
        default=False,
        description="Keep the Chat open for follow-up turns; default archives it after its turn.",
    )
    solo_mode: Optional[bool] = Field(
        default=None,
        description=(
            "Run without interactive approvals. Default: inherit the parent tab's setting; "
            "true without a parent, because nobody is watching to approve."
        ),
    )
    task_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=256,
        description="Bind this subagent to an existing WorkspaceTask.",
    )
    create_task: bool = Field(
        default=False,
        description="Create and bind a new delivery WorkspaceTask for this subagent.",
    )
    task_title: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=300,
        description="Title for the created WorkspaceTask (when create_task=True).",
    )
    task_goal: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=4000,
        description="Goal statement for the created WorkspaceTask (when create_task=True).",
    )
    task_worktree: bool = Field(
        default=False,
        description=(
            "Provision an isolated git feature worktree for the linked WorkspaceTask "
            "and run the subagent in that worktree."
        ),
    )
    task_mode: Optional[Literal["direct", "reviewed"]] = Field(
        default=None,
        description="Delivery mode when create_task=True (default: reviewed).",
    )
    auto_accept_on_pass: Optional[bool] = Field(
        default=None,
        description=(
            "Override auto-acceptance on blind-review pass when create_task=True "
            "(None: default smart policy, True: auto-accept, False: require human acceptance)."
        ),
    )

    _fields = field_validator(
        "model",
        "effort",
        "cwd",
        "env_preset",
        "parent_tab_id",
        "caller_tab_id",
        "caller_subagent_id",
        "name",
        "task_id",
        "task_title",
        "task_goal",
    )(_nonblank)

    @model_validator(mode="after")
    def _validate_task_options(self) -> "SubagentCreate":
        if self.task_id is not None and self.create_task:
            raise ValueError("Cannot combine task_id with create_task=True")
        if self.task_worktree and not self.create_task and self.task_id is None:
            raise ValueError("task_worktree=True requires create_task=True or task_id")
        return self


class SubagentSalvageToolStep(BaseModel):
    """One tool call recovered from a turn that never returned an answer."""

    name: str
    target: str = ""
    status: SubagentSalvageStepStatus = "completed"
    preview: str = ""


class SubagentSalvageGitState(BaseModel):
    """Read-only snapshot of the subagent's working directory at timeout."""

    branch: Optional[str] = None
    head_commit: Optional[str] = None
    detached: bool = False
    dirty_count: int = 0
    dirty_files: List[str] = Field(default_factory=list)
    untracked_count: int = 0


class SubagentSalvageDigest(BaseModel):
    """Bounded progress summary captured when a turn hits its deadline.

    ``final_text`` stays empty on a timeout: this digest is evidence of work in
    progress, not the model's answer. It is rendered into the turn error so a
    caller sees it without reading logs or git by hand.
    """

    elapsed_seconds: float = 0.0
    initial_timeout_seconds: Optional[float] = None
    effective_timeout_seconds: Optional[float] = None
    renewal_count: int = 0
    wind_down_issued: bool = False
    stream_events_read: int = 0
    tool_calls_total: int = 0
    tool_calls_failed: int = 0
    inflight_tools: List[SubagentSalvageToolStep] = Field(default_factory=list)
    recent_tools: List[SubagentSalvageToolStep] = Field(default_factory=list)
    last_assistant_text: Optional[str] = None
    last_thinking_text: Optional[str] = None
    git_state: Optional[SubagentSalvageGitState] = None
    notes: List[str] = Field(default_factory=list)


class SubagentTurn(BaseModel):
    notify_parent: SubagentNotifyParent = "auto"
    caller_collected_at: Optional[datetime] = None
    parent_notify_status: Optional[SubagentParentNotifyStatus] = None
    parent_notify_message_id: Optional[str] = None
    parent_notify_error: Optional[str] = None
    parent_notified_at: Optional[datetime] = None
    turn_id: str
    call_id: Optional[str] = None
    status: SubagentTurnStatus
    final_text: Optional[str] = None
    final_text_truncated: bool = False
    error: Optional[str] = None
    started_at: datetime
    completed_at: Optional[datetime] = None
    timeout_seconds: float
    # The caller's requested budget; ``timeout_seconds`` grows past it as the
    # turn proves it is still active. Kept so a report stays interpretable.
    initial_timeout_seconds: Optional[float] = None
    renewal_count: int = 0
    wind_down_issued: bool = False
    # Live efficiency & tiered parent-escalation telemetry.
    efficiency_state: str = "healthy"
    pause_auto_renew: bool = False
    advisory_escalated_at: Optional[datetime] = None
    advisory_acknowledged: bool = False
    advisory_acknowledged_by: Optional[str] = None
    advisory_message_id: Optional[str] = None
    salvage: Optional[SubagentSalvageDigest] = None
    request_digest: str = ""
    # Linked WorkspaceTask review cycle this turn belongs to (fencing & review routing).
    task_review_cycle: Optional[int] = None


class SubagentSteerRequest(BaseModel):
    """In-flight corrective steering instruction sent to a running subagent."""

    model_config = ConfigDict(extra="forbid")

    message: str
    restart_with_salvage: bool = Field(
        default=False,
        description=(
            "If the provider cannot steer in place, cancel gracefully, collect salvage, "
            "and start a warm follow-up turn carrying the steering instruction."
        ),
    )

    _message = field_validator("message")(_bounded_prompt)


class SubagentSteerResponse(BaseModel):
    """Outcome of an in-flight ``agent steer`` intervention."""

    subagent_id: str
    turn_id: Optional[str] = None
    delivery: Literal["in_flight", "queued_boundary", "restarted_with_salvage"]
    acknowledged: bool = True
    efficiency_reset: bool = True
    detail: str


class SubagentExtendRequest(BaseModel):
    """Explicit parent authorization to extend a running subagent's turn budget."""

    model_config = ConfigDict(extra="forbid")

    minutes: float = Field(..., ge=1.0, le=60.0)
    reason: Optional[str] = Field(default=None, max_length=500)

    _reason = field_validator("reason")(_nonblank)


class SubagentExtendResponse(BaseModel):
    """Outcome of an explicit ``agent extend`` budget authorization."""

    subagent_id: str
    turn_id: str
    added_minutes: float
    effective_timeout_seconds: float
    pause_auto_renew: bool = False
    acknowledged: bool = True
    reason: Optional[str] = None


class Subagent(BaseModel):
    notify_parent: SubagentNotifyParent = "auto"
    id: str
    tab_id: Optional[str] = None
    parent_tab_id: Optional[str] = None
    agent_type: AgentType
    tier: SubagentPriorityTier = "primary"
    model: Optional[str] = None
    effort: Optional[str] = None
    fast: Optional[bool] = None
    cwd: str
    env_preset: Optional[str] = None
    name: str
    keep: bool = False
    solo_mode: bool = True
    created_at: datetime
    created_by: Optional[str] = None
    call_id: Optional[str] = None
    request_digest: str = ""
    closed: bool = False
    closed_at: Optional[datetime] = None
    close_reason: Optional[str] = None
    # A timed-out subagent keeps its Chat open until this moment so the caller
    # can add one follow-up turn in place. Cleared on resume or on close.
    retain_until: Optional[datetime] = None
    # Optional delivery WorkspaceTask linkage and worktree provenance.
    task_id: Optional[str] = None
    task_execution_epoch: Optional[int] = None
    workspace_id: Optional[str] = None
    workspace_name: Optional[str] = None
    worktree_path: Optional[str] = None
    worktree_branch: Optional[str] = None
    turns: List[SubagentTurn] = Field(default_factory=list)


class SubagentTurnResult(BaseModel):
    """What a caller needs from one turn: identity, status and the final answer."""

    notify_parent: SubagentNotifyParent = "auto"
    caller_collected_at: Optional[datetime] = None
    parent_notify_status: Optional[SubagentParentNotifyStatus] = None
    parent_notify_message_id: Optional[str] = None
    parent_notify_error: Optional[str] = None
    parent_notified_at: Optional[datetime] = None

    subagent_id: str
    tab_id: Optional[str]
    turn_id: str
    status: SubagentTurnStatus
    final_text: Optional[str] = None
    final_text_truncated: bool = False
    error: Optional[str] = None
    started_at: datetime
    completed_at: Optional[datetime] = None
    timeout_seconds: float = 0.0
    initial_timeout_seconds: Optional[float] = None
    renewal_count: int = 0
    wind_down_issued: bool = False
    salvage: Optional[SubagentSalvageDigest] = None
    retain_until: Optional[datetime] = None
    resume_hint: Optional[str] = None
    keep: bool
    closed: bool
    task_id: Optional[str] = None
    workspace_id: Optional[str] = None
    workspace_name: Optional[str] = None
    worktree_path: Optional[str] = None
    worktree_branch: Optional[str] = None

    @classmethod
    def of(cls, subagent: Subagent, turn: SubagentTurn) -> "SubagentTurnResult":
        return cls(
            notify_parent=turn.notify_parent,
            caller_collected_at=turn.caller_collected_at,
            parent_notify_status=turn.parent_notify_status,
            parent_notify_message_id=turn.parent_notify_message_id,
            parent_notify_error=turn.parent_notify_error,
            parent_notified_at=turn.parent_notified_at,
            subagent_id=subagent.id,
            tab_id=subagent.tab_id,
            turn_id=turn.turn_id,
            status=turn.status,
            final_text=turn.final_text,
            final_text_truncated=turn.final_text_truncated,
            error=turn.error,
            started_at=turn.started_at,
            completed_at=turn.completed_at,
            timeout_seconds=turn.timeout_seconds,
            initial_timeout_seconds=turn.initial_timeout_seconds,
            renewal_count=turn.renewal_count,
            wind_down_issued=turn.wind_down_issued,
            salvage=turn.salvage,
            retain_until=subagent.retain_until,
            resume_hint=subagent_resume_hint(subagent, turn),
            keep=subagent.keep,
            closed=subagent.closed,
            task_id=subagent.task_id,
            workspace_id=subagent.workspace_id,
            workspace_name=subagent.workspace_name,
            worktree_path=subagent.worktree_path,
            worktree_branch=subagent.worktree_branch,
        )


class SubagentSummary(BaseModel):
    notify_parent: SubagentNotifyParent = "auto"
    last_caller_collected: bool = False
    parent_notify_status: Optional[SubagentParentNotifyStatus] = None
    parent_notify_message_id: Optional[str] = None
    parent_notify_error: Optional[str] = None
    parent_notified_at: Optional[datetime] = None
    id: str
    tab_id: Optional[str]
    parent_tab_id: Optional[str]
    agent_type: AgentType
    model: Optional[str]
    name: str
    keep: bool
    closed: bool
    close_reason: Optional[str]
    created_at: datetime
    turn_count: int
    last_turn_id: Optional[str]
    last_status: Optional[SubagentTurnStatus]
    last_summary: Optional[str] = None
    last_error: Optional[str] = None
    retain_until: Optional[datetime] = None
    resume_hint: Optional[str] = None
    task_id: Optional[str] = None
    workspace_id: Optional[str] = None
    workspace_name: Optional[str] = None
    worktree_path: Optional[str] = None
    worktree_branch: Optional[str] = None
    task_status: Optional[str] = None
    pending_approval: bool = False

    @classmethod
    def of(cls, subagent: Subagent) -> "SubagentSummary":
        last = subagent.turns[-1] if subagent.turns else None
        return cls(
            id=subagent.id,
            tab_id=subagent.tab_id,
            parent_tab_id=subagent.parent_tab_id,
            agent_type=subagent.agent_type,
            model=subagent.model,
            name=subagent.name,
            keep=subagent.keep,
            closed=subagent.closed,
            close_reason=subagent.close_reason,
            created_at=subagent.created_at,
            turn_count=len(subagent.turns),
            notify_parent=last.notify_parent if last else subagent.notify_parent,
            last_caller_collected=last is not None and last.caller_collected_at is not None,
            parent_notify_status=last.parent_notify_status if last else None,
            parent_notify_message_id=last.parent_notify_message_id if last else None,
            parent_notify_error=last.parent_notify_error if last else None,
            parent_notified_at=last.parent_notified_at if last else None,
            last_turn_id=last.turn_id if last else None,
            last_status=last.status if last else None,
            last_summary=subagent_summary_text(last.final_text or last.error) if last else None,
            last_error=subagent_summary_text(last.error) if (last and last.error) else None,
            retain_until=subagent.retain_until,
            resume_hint=subagent_resume_hint(subagent, last) if last else None,
            task_id=subagent.task_id,
            workspace_id=subagent.workspace_id,
            workspace_name=subagent.workspace_name,
            worktree_path=subagent.worktree_path,
            worktree_branch=subagent.worktree_branch,
        )
