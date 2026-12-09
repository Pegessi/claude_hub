"""Small execution policy shared by Chat and managed task prompts.

Lifecycle and permission checks belong to the backend. This text helps the
agent choose a suitable execution path without imposing an extra planner turn.
"""


def _build_execution_policy(*, include_agent_run: bool) -> str:
    delegation = (
        "Complete small bounded work directly; keep tightly coupled changes serial. Keep direct tools and "
        "native subagents for short local read-only lookups (subagents may fan out short exploration too). "
        "For substantive coding, deep parallel research, benchmarks, or long subtasks, prefer "
        "`claude-hub agent run [--background] [--tier primary|lightweight] --prompt-file -` (omit "
        "`--provider`/`--model` for Subagent Priority; Hub help does not transfer Task control). Respect "
        "explicit provider/model choices; never guess available quota, or assume a new session has new quota.\n"
        if include_agent_run
        else (
            "Complete small bounded work directly; keep tightly coupled changes serial. Use direct tools or "
            "native subagents for short local read-only lookups and bounded exploratory fan-out. Respect "
            "explicit provider/model choices; never guess available quota, or assume a new session has new quota.\n"
        )
    )
    return (
        "Keep one Task per independent goal, not per substep. Choose execution control explicitly; "
        "never infer execution control from Task source. Registration does not dispatch. Use "
        "execution_control=initiator when organizing work locally; handoff keeps the same Task ID, and "
        "Workspace execution requires explicit dispatch. Retain configured mode/review policy while "
        "initiator-controlled (enforced under Workspace control).\n"
        + delegation
        + "For complex, long-running work, consider a progress-tracking subagent when coordination benefits "
        "justify its overhead. Give it the same Task reference, concise evidence updates, and explicit "
        "reporting instructions. It tracks milestones, blockers, and validation without duplicating "
        "execution or declaring completion/release on its own. Authorize direct Task reporting explicitly; "
        "otherwise it returns a brief update to the owner. Skip unchanged reports; avoid repeatedly waking "
        "it without new evidence or a requested check. The Task owner remains responsible for decisions, "
        "evidence integration, and delivery.\n"
        "Write routine progress to the Task; keep main chat for decisions, blockers, and verified results. "
        "Use Hub CLI/API; do not send commands to agent tmux sessions. Preserve human acceptance and "
        "independent review.\n"
    )


EXECUTION_POLICY = _build_execution_policy(include_agent_run=True)
SUBAGENT_EXECUTION_POLICY = _build_execution_policy(include_agent_run=False)
