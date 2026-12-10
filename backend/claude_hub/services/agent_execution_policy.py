"""Small execution policy shared by Chat and managed task prompts.

Lifecycle, permission and ownership checks belong to the backend. This text is
the short *contract* an agent needs up front: how much to delegate, how to keep
writers disjoint, and what evidence reporting owes the Task. Process detail
(command flags, per-role tours) is deliberately omitted so an agent loads it on
demand with ``--help`` or the selected doc instead of carrying it every turn.
"""


def _build_execution_policy(*, include_agent_run: bool) -> str:
    delegation = (
        "Use native subagents only for short local read-only lookups. For substantive, parallel or "
        "long (>15m) work use `claude-hub agent run [--background] [--tier primary|lightweight] "
        "--prompt-file -` (omit `--provider`/`--model` so Subagent Priority decides; it does not "
        "transfer Task control). Respect explicit provider/model choices and never guess available "
        "quota.\n"
        if include_agent_run
        else "Use only the subagents this runtime exposes, for short local read-only lookups and "
        "bounded exploratory fan-out.\n"
    )
    return (
        "One Task per independent goal, never per substep. Choose execution control explicitly; "
        "never infer it from Task source. Registration is not dispatch: execution_control=initiator "
        "organizes locally, handoff keeps the same Task ID, and Workspace execution needs explicit "
        "dispatch.\n"
        "Complete small, tightly coupled work directly and serially; load process details on demand "
        "instead of restating them.\n"
        + delegation
        + "Fan out only when the work splits into disjoint write scopes (roughly 3+ independent files) "
        "or offloads isolated read-only/heavy work whose parallelism, context isolation or specialist "
        "check beats the handoff cost; there is no minimum agent count. Contract-first: every delegate "
        "gets objective, allowed paths (writer vs read-only), base/head, budget, stop_condition and "
        "evidence handoff. Keep one writer per scope; research and review stay read-only. Batch "
        "independent reads and checks in one call.\n"
        "Report routine progress to the Task; keep Chat for decisions, blockers and verified results. "
        "Use Hub CLI/API; do not send commands to agent tmux sessions. Preserve human acceptance and "
        "independent review.\n"
    )


EXECUTION_POLICY = _build_execution_policy(include_agent_run=True)
SUBAGENT_EXECUTION_POLICY = _build_execution_policy(include_agent_run=False)
