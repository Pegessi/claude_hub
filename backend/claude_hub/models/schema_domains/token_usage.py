"""Token usage accounting response schemas."""

from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field

TokenUsageCoverageState = Literal["complete", "partial", "unavailable", "no_turns"]
TokenUsageTimeRange = Literal["today", "7d", "30d", "all"]


class TokenCounters(BaseModel):
    """Normalized token counters with explicit cache breakdown.

    - ``input``: Total input tokens processed across turns (including cached
      reads and cache writes).
    - ``uncached_input``: Input tokens not served from provider prompt cache
      (``max(0, input - cached)``).
    - ``cached``: Provider-reported prompt cache hit / read tokens.
    - ``cache_write``: Provider-reported prompt cache creation / write tokens
      (reported by Anthropic/Claude and MASO).
    - ``output``: Total completion / output tokens generated.
    - ``reasoning``: Provider-reported reasoning / thinking output tokens
      (typically included in ``output`` by OpenAI/Codex/MASO/Antigravity).
    - ``total``: Effective non-cached token total
      (``max(0, input - cached) + output``), matching Hub Goal accounting.
    - ``gross_total``: Gross token volume including cached reads
      (``input + output``).
    """

    input: int = 0
    uncached_input: int = 0
    cached: int = 0
    cache_write: int = 0
    output: int = 0
    reasoning: int = 0
    total: int = 0
    gross_total: int = 0


class ModelTokenUsage(BaseModel):
    """Aggregated token usage for a single provider/model pair."""

    model: str
    provider: str
    turns: int = 0
    child_calls: int = 0
    usage: TokenCounters = Field(default_factory=TokenCounters)
    main_usage: TokenCounters = Field(default_factory=TokenCounters)
    child_usage: TokenCounters = Field(default_factory=TokenCounters)


class ChildAgentUsageItem(BaseModel):
    """One child-agent work item's token usage (Hub subagent or native child thread)."""

    id: str
    kind: Literal["hub_subagent", "native_subthread", "task_reviewer"]
    label: str
    provider: str
    model: Optional[str] = None
    status: Optional[str] = None
    parent_chat_id: Optional[str] = None
    parent_task_id: Optional[str] = None
    turn_id: Optional[str] = None
    turns: int = 0
    metered_turns: int = 0
    unmetered_turns: int = 0
    coverage: TokenUsageCoverageState = "no_turns"
    usage: TokenCounters = Field(default_factory=TokenCounters)


class ChatTokenUsageSummary(BaseModel):
    """Token usage summary for one Chat tab or Workspace managed session."""

    chat_id: str
    session_id: str
    title: str
    provider: str
    model: Optional[str] = None
    surface: Literal["direct_chat", "workspace_session", "subagent_chat"] = "direct_chat"
    workspace_id: Optional[str] = None
    workspace_name: Optional[str] = None
    archived: bool = False
    parent_chat_id: Optional[str] = None
    updated_at: Optional[str] = None
    turns: int = 0
    metered_turns: int = 0
    unmetered_turns: int = 0
    coverage: TokenUsageCoverageState = "no_turns"
    coverage_note: str = ""
    usage: TokenCounters = Field(default_factory=TokenCounters)
    main_usage: TokenCounters = Field(default_factory=TokenCounters)
    child_usage: TokenCounters = Field(default_factory=TokenCounters)
    child_count: int = 0
    children: List[ChildAgentUsageItem] = Field(default_factory=list)
    by_model: List[ModelTokenUsage] = Field(default_factory=list)


class TaskTokenUsageSummary(BaseModel):
    """Token usage summary for one Workspace Task (worker + reviewer + child agents)."""

    task_id: str
    workspace_id: str
    workspace_name: str
    title: str
    status: str
    task_mode: str = "direct"
    session_id: Optional[str] = None
    review_session_id: Optional[str] = None
    source_tab_id: Optional[str] = None
    updated_at: Optional[str] = None
    turns: int = 0
    metered_turns: int = 0
    unmetered_turns: int = 0
    coverage: TokenUsageCoverageState = "no_turns"
    coverage_note: str = ""
    usage: TokenCounters = Field(default_factory=TokenCounters)
    worker_usage: TokenCounters = Field(default_factory=TokenCounters)
    reviewer_usage: TokenCounters = Field(default_factory=TokenCounters)
    child_usage: TokenCounters = Field(default_factory=TokenCounters)
    child_count: int = 0
    children: List[ChildAgentUsageItem] = Field(default_factory=list)
    by_model: List[ModelTokenUsage] = Field(default_factory=list)


class ProviderCoverageSummary(BaseModel):
    """Coverage and accounting semantics for one provider."""

    provider: str
    chats: int = 0
    turns: int = 0
    metered_turns: int = 0
    unmetered_turns: int = 0
    coverage: TokenUsageCoverageState = "no_turns"
    semantics_note: str = ""
    usage: TokenCounters = Field(default_factory=TokenCounters)


class DailyTokenUsagePoint(BaseModel):
    """One local-calendar-day bucket of token usage."""

    date: str
    label: str
    turns: int = 0
    metered_turns: int = 0
    unmetered_turns: int = 0
    chats: int = 0
    tasks: int = 0
    models: int = 0
    top_model: Optional[str] = None
    usage: TokenCounters = Field(default_factory=TokenCounters)
    main_usage: TokenCounters = Field(default_factory=TokenCounters)
    child_usage: TokenCounters = Field(default_factory=TokenCounters)
    by_model: List[ModelTokenUsage] = Field(default_factory=list)


class TokenUsageWindowSnapshot(BaseModel):
    """Pre-aggregated token usage view for a specific time range (today, 7d, 30d, all)."""

    time_range: TokenUsageTimeRange = "all"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    totals: TokenCounters = Field(default_factory=TokenCounters)
    main_totals: TokenCounters = Field(default_factory=TokenCounters)
    child_totals: TokenCounters = Field(default_factory=TokenCounters)
    total_chats: int = 0
    total_tasks: int = 0
    total_turns: int = 0
    metered_turns: int = 0
    unmetered_turns: int = 0
    coverage: TokenUsageCoverageState = "no_turns"
    by_provider: List[ProviderCoverageSummary] = Field(default_factory=list)
    by_model: List[ModelTokenUsage] = Field(default_factory=list)
    by_chat: List[ChatTokenUsageSummary] = Field(default_factory=list)
    by_task: List[TaskTokenUsageSummary] = Field(default_factory=list)
    child_agents: List[ChildAgentUsageItem] = Field(default_factory=list)
    daily_series: List[DailyTokenUsagePoint] = Field(default_factory=list)


class TokenUsageResponse(BaseModel):
    """Complete token-usage snapshot across Hub Chats, Workspace Tasks, models, and child agents."""

    as_of: str
    time_range: TokenUsageTimeRange = "all"
    timezone: str = "Asia/Shanghai"
    today_date: str = ""
    today_totals: TokenCounters = Field(default_factory=TokenCounters)
    today_main_totals: TokenCounters = Field(default_factory=TokenCounters)
    today_child_totals: TokenCounters = Field(default_factory=TokenCounters)
    today_turns: int = 0
    today_models: int = 0
    totals: TokenCounters = Field(default_factory=TokenCounters)
    main_totals: TokenCounters = Field(default_factory=TokenCounters)
    child_totals: TokenCounters = Field(default_factory=TokenCounters)
    total_chats: int = 0
    total_tasks: int = 0
    total_turns: int = 0
    metered_turns: int = 0
    unmetered_turns: int = 0
    coverage: TokenUsageCoverageState = "no_turns"
    by_provider: List[ProviderCoverageSummary] = Field(default_factory=list)
    by_model: List[ModelTokenUsage] = Field(default_factory=list)
    by_chat: List[ChatTokenUsageSummary] = Field(default_factory=list)
    by_task: List[TaskTokenUsageSummary] = Field(default_factory=list)
    child_agents: List[ChildAgentUsageItem] = Field(default_factory=list)
    daily_series: List[DailyTokenUsagePoint] = Field(default_factory=list)
    windows: Dict[str, TokenUsageWindowSnapshot] = Field(default_factory=dict)
