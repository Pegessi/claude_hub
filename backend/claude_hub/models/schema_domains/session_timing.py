"""Session timing, Agent execution breakdown, and system bottleneck schemas.

Built strictly atop Claude Hub's existing structured ``stream_events`` and
durable documents (``tabs.json``, ``subagents.json``, ``goal_runs.json``,
``chat_messages.json``, ``workspaces/*/state.json``). Every duration uses
integer milliseconds (``_ms``) unless explicitly suffixed otherwise.
"""

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, PrivateAttr

TimingTimeRange = Literal["today", "7d", "30d", "all"]
TimingSeverity = Literal["high", "medium", "low"]
TimingBottleneckCategory = Literal[
    "llm_latency",
    "tool_execution",
    "subagent_orchestration",
    "context_management",
    "provider_reliability",
    "rework_and_steering",
    "external_pause",
]
TimingMetricCoverage = Literal["exact", "inferred", "partial", "unavailable"]


class LatencyStatsMs(BaseModel):
    """Summary distribution for a set of millisecond latency samples."""

    count: int = 0
    total_ms: int = 0
    avg_ms: int = 0
    p50_ms: int = 0
    p90_ms: int = 0
    max_ms: int = 0


class PhaseBreakdownMs(BaseModel):
    """Mutually exclusive, collectively exhaustive (MECE) intra-turn wall-clock split.

    Accounting invariants:
    - ``llm_total_ms == llm_wait_ms + llm_thinking_ms + llm_output_ms``
    - ``tool_total_ms == tool_shell_ms + tool_file_ms + tool_external_ms``
    - ``agent_active_ms == llm_total_ms + tool_total_ms + subagent_wait_ms
      + context_condense_ms + retry_reconnect_ms + unattributed_overhead_ms``
    - ``turn_wall_ms == agent_active_ms + human_approval_wait_ms``
    """

    llm_wait_ms: int = 0
    llm_thinking_ms: int = 0
    llm_output_ms: int = 0
    llm_total_ms: int = 0

    tool_shell_ms: int = 0
    tool_file_ms: int = 0
    tool_external_ms: int = 0
    tool_total_ms: int = 0

    subagent_wait_ms: int = 0
    context_condense_ms: int = 0
    retry_reconnect_ms: int = 0
    unattributed_overhead_ms: int = 0

    agent_active_ms: int = 0
    human_approval_wait_ms: int = 0
    turn_wall_ms: int = 0

    # Non-MECE overlays (never double-counted into turn_wall_ms)
    tool_cumulative_ms: int = 0
    tool_failed_ms: int = 0
    rework_agent_ms: int = 0


class ToolTimingSummary(BaseModel):
    """Aggregated execution statistics for one tool name."""

    name: str
    category: Literal["shell", "file", "external", "subagent", "approval"]
    calls: int = 0
    failed_calls: int = 0
    failure_rate: float = 0.0
    total_ms: int = 0
    failed_ms: int = 0
    avg_ms: int = 0
    p50_ms: int = 0
    p90_ms: int = 0
    max_ms: int = 0
    share_of_tool_ms: float = 0.0
    share_of_agent_ms: float = 0.0


class TurnTimingRecord(BaseModel):
    """Per-turn timing and diagnostic telemetry derived from ``stream_events``."""

    turn_id: str
    session_id: str
    tab_id: Optional[str] = None
    provider: str
    model: Optional[str] = None
    origin: str = "unknown"
    is_human_origin: bool = True
    mode: Optional[str] = None
    status: str = "unknown"
    stop_reason: Optional[str] = None
    is_closed: bool = True

    started_at: str
    ended_at: str
    gap_from_prev_turn_ms: Optional[int] = None
    gap_kind: Optional[
        Literal["active_inter_turn", "idle_boundary", "automated", "quick_steer"]
    ] = None

    phases: PhaseBreakdownMs = Field(default_factory=PhaseBreakdownMs)
    ttft_ms: Optional[int] = None
    llm_steps: int = 0
    avg_step_wait_ms: int = 0
    max_step_wait_ms: int = 0

    tool_calls: int = 0
    tool_failed_calls: int = 0
    tool_parallelism: float = 1.0
    tools_per_llm_step: float = 0.0

    condense_count: int = 0
    reconnect_attempts: int = 0
    error_count: int = 0
    error_samples: List[str] = Field(default_factory=list)
    approval_count: int = 0
    native_subthread_count: int = 0

    is_rework: bool = False
    rework_reasons: List[str] = Field(default_factory=list)

    # Token usage & efficiency (optional when provider reports usage)
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_hit_rate: Optional[float] = None
    effective_output_tps: Optional[float] = None


class SubagentTimingSummary(BaseModel):
    """Timing summary for an attached child subagent (Hub child tab or native thread)."""

    id: str
    kind: Literal["hub_subagent", "native_subthread", "task_reviewer"]
    label: str
    provider: str
    model: Optional[str] = None
    status: Optional[str] = None
    tab_id: Optional[str] = None
    turns: int = 0
    agent_active_ms: int = 0
    llm_total_ms: int = 0
    tool_total_ms: int = 0
    rework_agent_ms: int = 0
    error_count: int = 0


class GoalTimingSummary(BaseModel):
    """Goal Run orchestration context linked to a Chat tab."""

    goal_id: str
    status: str
    execution_owner: str = "hub_managed"
    turns_completed: int = 0
    strict_review: bool = False
    strict_review_rounds: int = 0
    review_steer_turns: int = 0
    signal_recovery_attempts: int = 0
    wall_ms: Optional[int] = None


class CacheLatencyCorrelation(BaseModel):
    """Empirical comparison of LLM step wait latency under low vs high prompt cache hit rates."""

    metered_turns: int = 0
    overall_cache_hit_rate: Optional[float] = None
    low_cache_turns: int = 0
    high_cache_turns: int = 0
    low_cache_avg_step_wait_ms: Optional[int] = None
    high_cache_avg_step_wait_ms: Optional[int] = None
    low_to_high_ratio: Optional[float] = None
    threshold_rate: float = 0.5


class TimingBottleneck(BaseModel):
    """Evidence-backed system or Agent bottleneck identified from trace timing."""

    code: str
    category: TimingBottleneckCategory
    severity: TimingSeverity
    title: str
    impact_ms: int = 0
    impact_share: float = 0.0
    summary: str
    evidence: Dict[str, Any] = Field(default_factory=dict)


class OptimizationSuggestion(BaseModel):
    """Discussable, verifiable optimization option requiring explicit human confirmation."""

    id: str
    title: str
    category: TimingBottleneckCategory
    priority: TimingSeverity
    hypothesis: str
    suggested_action: str
    expected_impact: str
    verification_metric: str
    evidence_refs: List[str] = Field(default_factory=list)
    requires_human_confirmation: bool = True


class TimingDataQuality(BaseModel):
    """Explicit observability coverage and data-anomaly accounting."""

    metric_coverage: Dict[str, TimingMetricCoverage] = Field(default_factory=dict)
    turnless_events_skipped: int = 0
    non_monotonic_timestamps_clamped: int = 0
    unclosed_turns: int = 0
    unmatched_tool_starts: int = 0
    unmatched_tool_completions: int = 0
    unmatched_approvals: int = 0
    provider_notes: List[str] = Field(default_factory=list)
    known_gaps: List[str] = Field(default_factory=list)


class ProviderTimingSummary(BaseModel):
    """Aggregated Agent execution timing for one provider."""

    provider: str
    sessions: int = 0
    turns: int = 0
    completed_turns: int = 0
    failed_turns: int = 0
    cancelled_turns: int = 0
    phases: PhaseBreakdownMs = Field(default_factory=PhaseBreakdownMs)
    ttft: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    turn_duration: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    llm_steps: int = 0
    tool_calls: int = 0
    tool_failed_calls: int = 0
    error_count: int = 0
    reconnect_attempts: int = 0
    condense_count: int = 0
    rework_rate: float = 0.0
    cache_hit_rate: Optional[float] = None


class ModelTimingSummary(BaseModel):
    """Aggregated Agent execution timing for one (provider, model) pair."""

    provider: str
    model: str
    turns: int = 0
    phases: PhaseBreakdownMs = Field(default_factory=PhaseBreakdownMs)
    ttft: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    turn_duration: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    avg_step_wait_ms: int = 0
    cache_hit_rate: Optional[float] = None
    effective_output_tps: Optional[float] = None


class OriginTimingSummary(BaseModel):
    """Timing breakdown grouped by turn trigger origin (web, feishu, goal, workspace, scheduled...)."""

    origin: str
    is_human_origin: bool = True
    turns: int = 0
    phases: PhaseBreakdownMs = Field(default_factory=PhaseBreakdownMs)
    rework_rate: float = 0.0


class DailyTimingPoint(BaseModel):
    """One local-calendar-day bucket of Agent execution timing."""

    date: str
    label: str
    sessions: int = 0
    turns: int = 0
    agent_active_ms: int = 0
    llm_total_ms: int = 0
    tool_total_ms: int = 0
    subagent_wait_ms: int = 0
    context_condense_ms: int = 0
    retry_reconnect_ms: int = 0
    rework_agent_ms: int = 0
    human_approval_wait_ms: int = 0
    error_count: int = 0


class SessionTimingIndexItem(BaseModel):
    """Compact per-session row inside a multi-session overview."""

    session_id: str
    tab_id: Optional[str] = None
    title: str
    provider: str
    models: List[str] = Field(default_factory=list)
    surface: Literal["direct_chat", "workspace_session", "subagent_chat"] = "direct_chat"
    workspace_id: Optional[str] = None
    workspace_name: Optional[str] = None
    archived: bool = False
    turns: int = 0
    failed_or_cancelled_turns: int = 0
    agent_active_ms: int = 0
    llm_share: float = 0.0
    tool_share: float = 0.0
    rework_share: float = 0.0
    p50_ttft_ms: int = 0
    error_count: int = 0
    top_bottleneck: Optional[str] = None
    last_activity_at: Optional[str] = None


class TaskTimingReport(BaseModel):
    """Workspace Task timing rollup covering queue, worker, reviewer, and external acceptance pauses."""

    schema_version: str = "1.0"
    generated_at: str
    task_id: str
    workspace_id: str
    workspace_name: str
    title: str
    status: str
    task_mode: str = "direct"
    execution_control: str = "workspace"
    session_id: Optional[str] = None
    review_session_id: Optional[str] = None
    review_cycle: int = 0
    review_attempts: int = 0

    created_at: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    wall_lifecycle_ms: Optional[int] = None
    queue_wait_ms: Optional[int] = None
    review_wait_ms: Optional[int] = None
    human_acceptance_wait_ms: Optional[int] = None

    worker_turns: int = 0
    reviewer_turns: int = 0
    worker_phases: PhaseBreakdownMs = Field(default_factory=PhaseBreakdownMs)
    reviewer_phases: PhaseBreakdownMs = Field(default_factory=PhaseBreakdownMs)
    combined_phases: PhaseBreakdownMs = Field(default_factory=PhaseBreakdownMs)
    top_tools: List[ToolTimingSummary] = Field(default_factory=list)
    bottlenecks: List[TimingBottleneck] = Field(default_factory=list)
    recommendations: List[OptimizationSuggestion] = Field(default_factory=list)
    coverage_note: str = ""


class SessionTimingReport(BaseModel):
    """Full timing & bottleneck analysis for one Chat tab or ManagedSession."""

    schema_version: str = "1.0"
    generated_at: str
    session_id: str
    tab_id: Optional[str] = None
    title: str
    provider: str
    models: List[str] = Field(default_factory=list)
    surface: Literal["direct_chat", "workspace_session", "subagent_chat"] = "direct_chat"
    workspace_id: Optional[str] = None
    workspace_name: Optional[str] = None
    archived: bool = False
    idle_threshold_seconds: int = 1800

    first_event_at: Optional[str] = None
    last_event_at: Optional[str] = None
    calendar_span_ms: int = 0

    turns_total: int = 0
    completed_turns: int = 0
    failed_turns: int = 0
    cancelled_turns: int = 0
    rework_turns: int = 0
    rework_rate: float = 0.0

    phases: PhaseBreakdownMs = Field(default_factory=PhaseBreakdownMs)
    phase_shares: Dict[str, float] = Field(default_factory=dict)

    ttft: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    turn_duration: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    llm_step_wait: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    tool_call_latency: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    inter_turn_active_gap: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    idle_boundaries_count: int = 0

    total_llm_steps: int = 0
    total_tool_calls: int = 0
    total_tool_failed_calls: int = 0
    tool_parallelism: float = 1.0
    avg_tools_per_llm_step: float = 0.0
    total_condense_count: int = 0
    total_reconnect_attempts: int = 0
    total_error_count: int = 0
    total_approval_count: int = 0

    cache_correlation: CacheLatencyCorrelation = Field(default_factory=CacheLatencyCorrelation)
    top_tools: List[ToolTimingSummary] = Field(default_factory=list)
    by_origin: List[OriginTimingSummary] = Field(default_factory=list)
    child_subagents: List[SubagentTimingSummary] = Field(default_factory=list)
    child_subagent_total_ms: int = 0
    goal_runs: List[GoalTimingSummary] = Field(default_factory=list)
    turns: List[TurnTimingRecord] = Field(default_factory=list)

    bottlenecks: List[TimingBottleneck] = Field(default_factory=list)
    recommendations: List[OptimizationSuggestion] = Field(default_factory=list)
    data_quality: TimingDataQuality = Field(default_factory=TimingDataQuality)


class TimingOverviewReport(BaseModel):
    """Cross-session Agent execution timing and system bottleneck overview."""

    _matched_turns: List[TurnTimingRecord] = PrivateAttr(default_factory=list)
    schema_version: str = "1.0"
    generated_at: str
    time_range: TimingTimeRange = "7d"
    timezone: str = "UTC"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    idle_threshold_seconds: int = 1800
    include_automated: bool = False
    filters: Dict[str, Any] = Field(default_factory=dict)

    sessions_analyzed: int = 0
    sessions_total_matched: int = 0
    turns_total: int = 0
    completed_turns: int = 0
    failed_turns: int = 0
    cancelled_turns: int = 0
    rework_turns: int = 0
    rework_rate: float = 0.0

    phases: PhaseBreakdownMs = Field(default_factory=PhaseBreakdownMs)
    phase_shares: Dict[str, float] = Field(default_factory=dict)

    ttft: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    turn_duration: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    llm_step_wait: LatencyStatsMs = Field(default_factory=LatencyStatsMs)
    tool_call_latency: LatencyStatsMs = Field(default_factory=LatencyStatsMs)

    total_llm_steps: int = 0
    total_tool_calls: int = 0
    total_tool_failed_calls: int = 0
    tool_parallelism: float = 1.0
    avg_tools_per_llm_step: float = 0.0
    total_condense_count: int = 0
    total_reconnect_attempts: int = 0
    total_error_count: int = 0
    total_approval_count: int = 0

    cache_correlation: CacheLatencyCorrelation = Field(default_factory=CacheLatencyCorrelation)
    by_provider: List[ProviderTimingSummary] = Field(default_factory=list)
    by_model: List[ModelTimingSummary] = Field(default_factory=list)
    by_origin: List[OriginTimingSummary] = Field(default_factory=list)
    top_tools: List[ToolTimingSummary] = Field(default_factory=list)
    top_sessions: List[SessionTimingIndexItem] = Field(default_factory=list)
    daily_series: List[DailyTimingPoint] = Field(default_factory=list)

    bottlenecks: List[TimingBottleneck] = Field(default_factory=list)
    recommendations: List[OptimizationSuggestion] = Field(default_factory=list)
    data_quality: TimingDataQuality = Field(default_factory=TimingDataQuality)


# ---------------------------------------------------------------------------
# Forensic Root-Cause Insights & Before/After Verification Schemas
# ---------------------------------------------------------------------------

ComparisonVerdict = Literal["improved", "regressed", "neutral", "insufficient_data", "confounded"]
ParetoVerdict = Literal[
    "pareto_win",
    "quality_regressed",
    "efficiency_regressed",
    "neutral",
    "insufficient_data",
]


class ForensicEvidenceItem(BaseModel):
    """Single clickable trace sample backing an optimization playbook."""

    tab_id: str
    session_title: str
    provider: str = "unknown"
    turn_id: str = ""
    metric: str = ""
    snippet: str = ""


class ActionablePlaybookItem(BaseModel):
    """Concrete, evidence-backed optimization proposal mined from real trace payloads."""

    rank: int = Field(default=1, ge=1)
    id: str
    priority: TimingSeverity = "medium"
    category: str
    title: str
    impact_ms: int = Field(default=0, ge=0)
    estimated_save_ms: int = Field(default=0, ge=0)
    occurrence_count: int = Field(default=0, ge=0)
    why: str
    concrete_fix: str
    verification: str
    requires_human_confirmation: bool = True
    evidence: List[ForensicEvidenceItem] = Field(default_factory=list)
    # Recency accounting: a playbook can be large over the window yet already resolved.
    active_24h_occurrences: int = Field(default=0, ge=0)
    active_24h_impact_ms: int = Field(default=0, ge=0)
    last_seen_at: Optional[str] = None
    provider_occurrences: Dict[str, int] = Field(default_factory=dict)
    provider_impact_ms: Dict[str, int] = Field(default_factory=dict)
    active_24h_by_provider: Dict[str, int] = Field(default_factory=dict)


class SlowCommandCategorySummary(BaseModel):
    """Aggregated slow shell/exec/wait commands (>= 20s) by command pattern."""

    category: str
    calls: int = Field(default=0, ge=0)
    failed_calls: int = Field(default=0, ge=0)
    total_ms: int = Field(default=0, ge=0)
    by_provider: Dict[str, int] = Field(default_factory=dict)


class SlowCommandRecord(BaseModel):
    """Single slow shell/exec/wait call sample."""

    tab_id: str
    session_title: str
    provider: str = "unknown"
    turn_id: str = ""
    tool: str
    category: str
    duration_ms: int = Field(default=0, ge=0)
    failed: bool = False
    cmd: str = ""


class FailureClusterExample(BaseModel):
    """Representative failed tool call sample."""

    tab_id: str
    session_title: str
    provider: str = "unknown"
    turn_id: str = ""
    tool: str
    duration_ms: int = Field(default=0, ge=0)
    cmd: str = ""
    error: str = ""


class FailureClusterRecord(BaseModel):
    """Clustered tool call failures sharing a concrete root cause."""

    cluster_id: str
    label: str
    count: int = Field(default=0, ge=0)
    total_ms: int = Field(default=0, ge=0)
    providers: Dict[str, int] = Field(default_factory=dict)
    tools: Dict[str, int] = Field(default_factory=dict)
    examples: List[FailureClusterExample] = Field(default_factory=list)


class SerialChainToolCount(BaseModel):
    tool: str
    count: int = Field(default=0, ge=0)


class SerialChainTurnRecord(BaseModel):
    """Turn with repeated consecutive single-tool steps amplifying LLM round-trip wait."""

    tab_id: str
    session_title: str
    provider: str = "unknown"
    turn_id: str = ""
    single_steps: int = Field(default=0, ge=0)
    total_steps: int = Field(default=0, ge=0)
    single_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    inter_step_wait_ms: int = Field(default=0, ge=0)
    # MASO single-call `exec` containers are one-tool steps too, but they are priced by
    # `batch-maso-exec-single-calls`. These three fields separate the residual this entry owns.
    code_mode_steps: int = Field(default=0, ge=0)
    residual_steps: int = Field(default=0, ge=0)
    residual_wait_ms: int = Field(default=0, ge=0)
    top_tools: List[SerialChainToolCount] = Field(default_factory=list)


class CancelAutopsyBucket(BaseModel):
    """Cancelled/failed turn rollup grouped by what the Agent was doing when stopped."""

    bucket: str
    count: int = Field(default=0, ge=0)
    sunk_ms: int = Field(default=0, ge=0)
    providers: Dict[str, int] = Field(default_factory=dict)


class CancelAutopsyTurnRecord(BaseModel):
    """Single cancelled or failed turn autopsy entry."""

    tab_id: str
    session_title: str
    provider: str = "unknown"
    turn_id: str = ""
    status: str = "cancelled"
    sunk_ms: int = Field(default=0, ge=0)
    bucket: str = ""
    detail: str = ""


class ProviderErrorCluster(BaseModel):
    """Aggregated provider/transport error pattern."""

    sig: str
    label: str
    count: int = Field(default=0, ge=0)
    providers: Dict[str, int] = Field(default_factory=dict)
    examples: List[Dict[str, str]] = Field(default_factory=list)


class MasoExecPatternRecord(BaseModel):
    """One Agent turn's MASO Code Mode `exec` shape, separating LLM round-trips from in-exec serialization.

    ``exec`` is a batch container: the model emits JS that may issue several ``tools.*`` calls.
    A single-call ``exec`` therefore still costs one full LLM round-trip per tool, which is the
    MASO equivalent of a one-tool LLM step; a multi-call ``exec`` without ``Promise.all`` serializes
    tool time inside the container instead of adding round-trips.
    """

    tab_id: str
    session_title: str
    provider: str = "maso"
    turn_id: str = ""
    exec_calls: int = Field(default=0, ge=0)
    single_call_exec: int = Field(default=0, ge=0)
    batched_exec: int = Field(default=0, ge=0)
    unbatched_multi_exec: int = Field(default=0, ge=0)
    serial_inner_calls: int = Field(default=0, ge=0)
    polling_exec: int = Field(default=0, ge=0)
    inter_step_wait_ms: int = Field(default=0, ge=0)
    sample: str = ""


class ExecPollingRecord(BaseModel):
    """Single MASO ``exec``/``wait`` call that blocked on an in-script sleep or poll loop."""

    tab_id: str
    session_title: str
    provider: str = "maso"
    turn_id: str = ""
    tool: str = "exec"
    pattern: str = "sleep"
    duration_ms: int = Field(default=0, ge=0)
    timed_out: bool = False
    cmd: str = ""


class InterruptedTurnRecord(BaseModel):
    """A turn that never reached a clean completion, with the attributed cause."""

    tab_id: str
    session_title: str
    provider: str = "unknown"
    turn_id: str = ""
    status: str = "incomplete"
    cause: str = "unknown"
    system_caused: bool = False
    sunk_ms: int = Field(default=0, ge=0)
    restarts: int = Field(default=0, ge=0)
    started_at: Optional[str] = None
    last_at: Optional[str] = None
    detail: str = ""


class TurnRetryStallRecord(BaseModel):
    """A turn that sat in provider-reported automatic ``retrying`` with no visible progress."""

    tab_id: str
    session_title: str
    provider: str = "unknown"
    turn_id: str = ""
    stall_ms: int = Field(default=0, ge=0)
    started_at: Optional[str] = None
    last_at: Optional[str] = None
    retries: int = Field(default=0, ge=0)
    last_text: str = ""


class QueueStallRecord(BaseModel):
    """One Chat inbox envelope parked behind an unresolved head of line.

    ``blocks_queue`` follows ``ChatMessageEnvelope.blocks_queue``: a scheduled run that ends up
    ``uncertain`` does not own the tab FIFO, so it is parked rather than blocking. ``ongoing`` is
    true while the envelope is still in the fence state, in which case ``stall_ms`` runs to the
    end of the analysed window instead of to a resolution timestamp.
    """

    tab_id: str
    state: str = "uncertain"
    waiting_reason: Optional[str] = None
    stall_ms: int = Field(default=0, ge=0)
    started_at: Optional[str] = None
    resolved_at: Optional[str] = None
    principal: str = ""
    detail: str = ""
    ongoing: bool = True
    blocks_queue: bool = True


class LivenessAttentionRecord(BaseModel):
    """One `liveness_attention` (`task_stalled`/`task_attention`) notification, with its clock."""

    at: str = ""
    kind: str = "task_stalled"
    task_id: str = ""
    detail: str = ""


class FirstTurnInjectionRecord(BaseModel):
    """First observed turn of one session, priced by the fixed payload it injects every turn."""

    tab_id: str
    session_title: str
    provider: str = "unknown"
    prompt_chars: int = Field(default=0, ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    uncached_input_tokens: int = Field(default=0, ge=0)
    uncached_per_step: int = Field(default=0, ge=0)
    steps: int = Field(default=0, ge=0)
    attachments: int = Field(default=0, ge=0)
    origin: str = "unknown"
    basis: str = "prompt_chars"
    detail: str = ""


class ContextPressureRecord(BaseModel):
    """A turn whose context had to be condensed or that carried an oversized prompt."""

    tab_id: str
    session_title: str
    provider: str = "unknown"
    turn_id: str = ""
    prompt_tokens: int = Field(default=0, ge=0)
    condense_events: int = Field(default=0, ge=0)
    detail: str = ""


class ProviderBottleneckActivity(BaseModel):
    """Per-provider occurrence and impact split for one detected bottleneck."""

    provider: str
    occurrences: int = Field(default=0, ge=0)
    impact_ms: int = Field(default=0, ge=0)
    active_24h_occurrences: int = Field(default=0, ge=0)
    active_24h_impact_ms: int = Field(default=0, ge=0)


class TimingRecencySummary(BaseModel):
    """Explicit recency accounting so a resolved historical incident cannot hide a fresh one."""

    window_end: Optional[str] = None
    active_24h_start: Optional[str] = None
    active_24h_turns: int = Field(default=0, ge=0)
    active_24h_errors: int = Field(default=0, ge=0)
    active_24h_sunk_ms: int = Field(default=0, ge=0)
    active_24h_single_steps: int = Field(default=0, ge=0)
    latest_issue_at: Optional[str] = None
    active_playbooks: List[str] = Field(default_factory=list)
    stale_playbooks: List[str] = Field(default_factory=list)
    note: str = ""


class ForensicKpiSnapshot(BaseModel):
    """Compact quick-win KPI snapshot tracked across before/after windows."""

    serial_single_steps: int = Field(default=0, ge=0)
    serial_inter_step_wait_ms: int = Field(default=0, ge=0)
    serial_code_mode_steps: int = Field(default=0, ge=0)
    serial_residual_steps: int = Field(default=0, ge=0)
    serial_residual_inter_step_wait_ms: int = Field(default=0, ge=0)
    sync_polling_calls: int = Field(default=0, ge=0)
    sync_polling_ms: int = Field(default=0, ge=0)
    subagent_task_sunk_ms: int = Field(default=0, ge=0)
    provider_delivery_failures: int = Field(default=0, ge=0)
    env_path_errors: int = Field(default=0, ge=0)
    search_timeouts: int = Field(default=0, ge=0)
    maso_js_syntax_errors: int = Field(default=0, ge=0)
    # MASO Code Mode `exec` container decomposition.
    maso_exec_calls: int = Field(default=0, ge=0)
    maso_exec_single_call_steps: int = Field(default=0, ge=0)
    maso_exec_unbatched_inner_calls: int = Field(default=0, ge=0)
    maso_exec_polling_calls: int = Field(default=0, ge=0)
    maso_exec_polling_ms: int = Field(default=0, ge=0)
    maso_exec_payload_errors: int = Field(default=0, ge=0)
    # Cross-provider sunk time that never reached a clean completion.
    interrupted_turn_count: int = Field(default=0, ge=0)
    interrupted_turn_sunk_ms: int = Field(default=0, ge=0)
    noncompleted_turn_sunk_ms: int = Field(default=0, ge=0)
    provider_retry_stall_ms: int = Field(default=0, ge=0)
    queue_stall_count: int = Field(default=0, ge=0)
    queue_stall_ms: int = Field(default=0, ge=0)
    queue_waiting_count: int = Field(default=0, ge=0)
    queue_waiting_ms: int = Field(default=0, ge=0)
    liveness_attention_events: int = Field(default=0, ge=0)
    # Turn-1 fixed injection / context pressure.
    first_turn_sessions: int = Field(default=0, ge=0)
    first_turn_prompt_chars_p90: int = Field(default=0, ge=0)
    first_turn_prompt_chars_max: int = Field(default=0, ge=0)
    # Turn-1 provider usage: the fixed preamble is also visible as uncached input per LLM step,
    # which is the only signal available on human Chats whose `turn_started.summary` is just the
    # user's own message.
    first_turn_token_sessions: int = Field(default=0, ge=0)
    first_turn_uncached_per_step_max: int = Field(default=0, ge=0)
    context_condensing_events: int = Field(default=0, ge=0)
    context_bloat_turns: int = Field(default=0, ge=0)
    # Recency.
    active_24h_sunk_ms: int = Field(default=0, ge=0)
    active_24h_single_steps: int = Field(default=0, ge=0)


class TimingInsightsReport(BaseModel):
    """Payload-level forensic root-cause report & concrete optimization playbooks.

    The forensic upgrade only *adds* optional sections (``recency``, ``kpis`` fields, per-detector
    tables), so the payload version stays ``1.0``: existing consumers keep working and the extra
    fields are additive. The internal distill-cache version (``FORENSIC_DISTILL_VERSION``) is what
    forces a recompute when the distilled shape widens.
    """

    schema_version: str = Field(default="1.0")
    generated_at: str
    window: str = "7d"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    timezone: str = "UTC"
    provider: Optional[str] = None
    include_automated: bool = False
    sessions_scanned: int = Field(default=0, ge=0)
    turns_scanned: int = Field(default=0, ge=0)
    total_estimated_save_ms: int = Field(default=0, ge=0)
    kpis: ForensicKpiSnapshot = Field(default_factory=ForensicKpiSnapshot)
    playbooks: List[ActionablePlaybookItem] = Field(default_factory=list)
    slow_command_categories: List[SlowCommandCategorySummary] = Field(default_factory=list)
    slow_commands: List[SlowCommandRecord] = Field(default_factory=list)
    failure_clusters: List[FailureClusterRecord] = Field(default_factory=list)
    serial_chains_by_provider: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    serial_chains: List[SerialChainTurnRecord] = Field(default_factory=list)
    cancel_autopsy_buckets: List[CancelAutopsyBucket] = Field(default_factory=list)
    cancel_autopsy_turns: List[CancelAutopsyTurnRecord] = Field(default_factory=list)
    provider_errors: List[ProviderErrorCluster] = Field(default_factory=list)
    recency: TimingRecencySummary = Field(default_factory=TimingRecencySummary)
    maso_exec_patterns: List[MasoExecPatternRecord] = Field(default_factory=list)
    exec_polling: List[ExecPollingRecord] = Field(default_factory=list)
    interrupted_turns: List[InterruptedTurnRecord] = Field(default_factory=list)
    turn_retry_stalls: List[TurnRetryStallRecord] = Field(default_factory=list)
    queue_stalls: List[QueueStallRecord] = Field(default_factory=list)
    liveness_attention: List[LivenessAttentionRecord] = Field(default_factory=list)
    first_turn_injection: List[FirstTurnInjectionRecord] = Field(default_factory=list)
    context_pressure: List[ContextPressureRecord] = Field(default_factory=list)
    providers_scanned: List[str] = Field(default_factory=list)


class TimingMetricDelta(BaseModel):
    """Single before-vs-after metric comparison with direction-aware verdict."""

    key: str
    label: str
    unit: str = ""
    higher_is_better: bool = False
    before: Optional[float] = None
    after: Optional[float] = None
    delta: Optional[float] = None
    pct_change: Optional[float] = None
    ci_low: Optional[float] = None
    ci_high: Optional[float] = None
    p_value: Optional[float] = None
    stat_method: str = "point_diff"
    verdict: ComparisonVerdict = "neutral"


class WindowQualitySummary(BaseModel):
    """Real quality/review outcomes extracted from Hub SQLite for Pareto gating."""

    goal_review_pass: int = Field(default=0, ge=0)
    goal_review_block: int = Field(default=0, ge=0)
    goal_review_pass_rate: Optional[float] = None
    task_review_pass: int = Field(default=0, ge=0)
    task_review_fail: int = Field(default=0, ge=0)
    task_review_pass_rate: Optional[float] = None


class TimingComparisonWindowMeta(BaseModel):
    """Metadata and sample size for one side of a before/after comparison."""

    label: str
    start_date: str
    end_date: str
    sessions: int = Field(default=0, ge=0)
    turns: int = Field(default=0, ge=0)
    agent_active_ms: int = Field(default=0, ge=0)
    provider_shares: Dict[str, float] = Field(default_factory=dict)
    quality: WindowQualitySummary = Field(default_factory=WindowQualitySummary)


class TimingComparisonReport(BaseModel):
    """Objective before-vs-after timing & quick-win verification report."""

    schema_version: str = Field(default="1.0")
    generated_at: str
    timezone: str = "UTC"
    provider: Optional[str] = None
    include_automated: bool = False
    min_turns_guardrail: int = Field(default=20, ge=1)
    min_sessions_guardrail: int = Field(default=10, ge=1)
    sample_sufficient: bool = False
    provider_mix_tvd: float = Field(default=0.0, ge=0.0, le=1.0)
    confounded: bool = False
    confounding_warnings: List[str] = Field(default_factory=list)
    overall_verdict: ComparisonVerdict = "insufficient_data"
    summary: str = ""
    before: TimingComparisonWindowMeta
    after: TimingComparisonWindowMeta
    macro_deltas: List[TimingMetricDelta] = Field(default_factory=list)
    quality_deltas: List[TimingMetricDelta] = Field(default_factory=list)
    forensic_deltas: List[TimingMetricDelta] = Field(default_factory=list)


class TimingBundleReport(BaseModel):
    """Single-pass Execution Efficiency bundle combining overview, forensic insights, and comparison."""

    schema_version: str = Field(default="1.0")
    generated_at: str
    time_range: TimingTimeRange = "7d"
    overview: TimingOverviewReport
    insights: TimingInsightsReport
    compare: Optional[TimingComparisonReport] = None
