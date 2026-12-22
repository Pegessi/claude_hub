"""Cross-model strict review gate for Hub-managed Chat Goals."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import signal
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Sequence

from ...models import AgentType, StreamModelOption
from ...models.goal_run import (
    GOAL_STRICT_REVIEW_HARD_MAX_ROUNDS,
    GOAL_STRICT_REVIEW_MAX_ROUNDS,
    TERMINAL_GOAL_STATUSES,
    GoalCheckpoint,
    GoalDispatchState,
    GoalRun,
    GoalRunStatus,
    GoalStrictReviewFinding,
    GoalStrictReviewRound,
)
from .. import maso_discovery
from ..cross_review_settings import read_cross_review_settings
from ..cross_reviewer import (
    _ORIGINAL_DISCOVER_MASO_SERVICE,
    CrossReviewCandidate,
    StrictReviewerTarget,
    candidate_identity,
    canonical_maso_base_model,
    is_candidate_ineligible,
    is_candidate_quota_exhausted,
    read_cached_quota_map,
    resolve_active_maso_tab_model,
    resolve_candidate_variant,
    resolve_cursor_fast_model,
    select_cross_reviewer_candidates,
)
from ..maso_discovery import discover_maso_service

logger = logging.getLogger(__name__)

_GOAL_REVIEW_RE = re.compile(
    r"<goal-review>\s*(\{.*?\})\s*</goal-review>",
    re.IGNORECASE | re.DOTALL,
)
from .review_context import (
    _CD_PATH_RE,
    _DEFAULT_REVIEW_TIMEOUT_SECONDS,
    _EXIT_CODE_TEXT_RE,
    _GIT_C_PATH_RE,
    _GIT_CMD_TIMEOUT_SECONDS,
    _GOAL_CHECKPOINT_STRIP_RE,
    _GOAL_STATUS_STRIP_RE,
    _LARGE_DIFF_FILE_THRESHOLD,
    _LARGE_DIFF_LINE_THRESHOLD,
    _LARGE_DIFF_REVIEW_TIMEOUT_SECONDS,
    _MAX_ASSISTANT_EXCERPT_CHARS,
    _MAX_GIT_STDERR_BYTES,
    _MAX_GIT_STDOUT_BYTES,
    _MAX_GIT_SUMMARY_CHARS,
    _MAX_LESSONS_CHARS,
    _MAX_RE_REVIEW_AUTHOR_RESPONSE_CHARS,
    _MAX_REVIEW_MD_BYTES,
    _MAX_REVIEW_MD_CHARS,
    _MAX_USER_INTENT_CHARS,
    _MAX_VERIFICATION_SUMMARY_CHARS,
    _PROTECTED_BRANCHES,
    _VERIFICATION_CMD_RE,
    _WORKTREE_MARKER_SEG_RE,
    _WORKTREE_PATH_RE,
    ReviewContinuationDecision,
    StrictReviewContext,
    StrictReviewerCallback,
    StrictReviewOutcome,
    _collect_parent_tab_facts_sync,
    _collect_single_dir_git_snapshot,
    _collect_workspace_memory_sync,
    _detect_referenced_worktrees_sync,
    _DirGitSnapshot,
    _extract_existing_dir_sync,
    _GitOutputOverflow,
    _indent_block,
    _ParentTabFacts,
    _parse_numstat,
    _read_bounded_review_md,
    _read_stream_bounded,
    _resolve_recent_git_toplevels,
    _resolve_worktree_probe_from_match,
    _run_git_command,
    _verify_worktree_probes,
    _WorktreeCandidateProbe,
    block_unverifiable_push,
    collect_strict_review_context,
    inspect_push_candidate,
    invalidate_push_authorization,
    resolve_strict_review_timeout_seconds,
)

_LINE_SUFFIX_RE = re.compile(r":\d+(?::\d+)?$")
_TOKEN_4_RE = re.compile(r"[a-z0-9_]{4,}")
_TOKEN_2_RE = re.compile(r"[a-z0-9_]{2,}")
_STOPWORDS = frozenset(
    {
        "that",
        "this",
        "with",
        "from",
        "when",
        "have",
        "does",
        "should",
        "must",
        "into",
        "only",
        "also",
        "still",
    }
)
_MAX_REVIEW_JSON_CHARS = 32 * 1024
_MAX_PARSED_FINDINGS = 500
_MAX_RETAINED_FINDINGS = 30


def _normalize_finding_file(raw_file: str | None) -> str:
    if not raw_file:
        return ""
    cleaned = raw_file.strip().replace("\\", "/").lower()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = _LINE_SUFFIX_RE.sub("", cleaned)
    return cleaned


def _finding_tokens(summary: str) -> set[str]:
    lowered = summary.lower()
    tokens = {tok for tok in _TOKEN_4_RE.findall(lowered) if tok not in _STOPWORDS}
    if not tokens:
        tokens = set(_TOKEN_2_RE.findall(lowered))
    return tokens


def _findings_match(a: GoalStrictReviewFinding, b: GoalStrictReviewFinding) -> bool:
    file_a = _normalize_finding_file(a.file)
    file_b = _normalize_finding_file(b.file)
    tokens_a = _finding_tokens(a.summary)
    tokens_b = _finding_tokens(b.summary)
    if not tokens_a and not tokens_b:
        jaccard = 1.0 if a.summary.strip().lower() == b.summary.strip().lower() else 0.0
    else:
        union = tokens_a | tokens_b
        jaccard = (len(tokens_a & tokens_b) / len(union)) if union else 0.0

    if file_a and file_b:
        return file_a == file_b and jaccard >= 0.35
    if not file_a and not file_b:
        return jaccard >= 0.50
    return jaccard >= 0.65


def _blocking_findings(
    round_record: GoalStrictReviewRound,
) -> list[GoalStrictReviewFinding]:
    return [f for f in round_record.findings if f.severity in {"P0", "P1"}]


def _blocker_count(round_record: GoalStrictReviewRound) -> int:
    blockers = _blocking_findings(round_record)
    if round_record.verdict == "BLOCK":
        return max(1, len(blockers))
    return len(blockers)


def _active_epoch_history(
    history: Sequence[GoalStrictReviewRound],
) -> list[GoalStrictReviewRound]:
    items = list(history)
    if not items:
        return []
    current_cycle = getattr(items[-1], "cycle", 1)
    cycle_items = [item for item in items if getattr(item, "cycle", 1) == current_cycle]
    for idx in range(len(cycle_items) - 1, -1, -1):
        if cycle_items[idx].round_number == 1:
            return cycle_items[idx:]
    return cycle_items


def evaluate_review_continuation(
    history: Sequence[GoalStrictReviewRound],
    *,
    base_max_rounds: int = GOAL_STRICT_REVIEW_MAX_ROUNDS,
    hard_max_rounds: int = GOAL_STRICT_REVIEW_HARD_MAX_ROUNDS,
) -> ReviewContinuationDecision:
    """Determine whether a BLOCK review round should continue, grant convergence grace, or stop."""
    epoch = _active_epoch_history(history)
    if not epoch:
        return ReviewContinuationDecision(
            should_continue=True,
            reason="continue",
            effective_max_rounds=base_max_rounds,
            status_note="",
        )

    current = epoch[-1]
    r = len(epoch)
    b_curr = _blocker_count(current)

    if len(epoch) >= 2:
        prev = epoch[-2]
        b_prev = _blocker_count(prev)
        curr_blockers = _blocking_findings(current)
        prev_blockers = _blocking_findings(prev)
        if b_curr >= b_prev and curr_blockers and prev_blockers:
            matched = sum(
                1 for fa in curr_blockers if any(_findings_match(fa, fb) for fb in prev_blockers)
            )
            if (matched / b_curr) >= 0.5:
                return ReviewContinuationDecision(
                    should_continue=False,
                    reason="impasse",
                    effective_max_rounds=max(base_max_rounds, r),
                    status_note=(
                        f"Strict cross-review stopped early on round {r} due to a recurring "
                        "blocker impasse; steer the Goal or complete manually"
                    ),
                )

        if r >= base_max_rounds:
            if r < hard_max_rounds and b_curr < b_prev:
                effective_max = min(hard_max_rounds, r + 1)
                return ReviewContinuationDecision(
                    should_continue=True,
                    reason="converging_grace",
                    effective_max_rounds=effective_max,
                    status_note=(
                        f"Blocking findings decreased ({b_prev} -> {b_curr}); "
                        f"granted convergence grace round {r + 1}/{effective_max}"
                    ),
                )
            return ReviewContinuationDecision(
                should_continue=False,
                reason="max_rounds",
                effective_max_rounds=max(base_max_rounds, r),
                status_note=(
                    f"Strict cross-review reached {r}/{max(base_max_rounds, r)} rounds "
                    "without consensus"
                ),
            )

    if r >= base_max_rounds:
        return ReviewContinuationDecision(
            should_continue=False,
            reason="max_rounds",
            effective_max_rounds=max(base_max_rounds, r),
            status_note=(
                f"Strict cross-review reached {r}/{max(base_max_rounds, r)} rounds "
                "without consensus"
            ),
        )

    return ReviewContinuationDecision(
        should_continue=True,
        reason="continue",
        effective_max_rounds=base_max_rounds,
        status_note="",
    )


def _bounded_author_re_review_response(assistant_text: str) -> str:
    """Strip Goal protocol control tags and cap author R2+ response to <=2000 chars."""
    cleaned = _GOAL_CHECKPOINT_STRIP_RE.sub("", assistant_text)
    cleaned = _GOAL_STATUS_STRIP_RE.sub("", cleaned).strip()
    if len(cleaned) <= _MAX_RE_REVIEW_AUTHOR_RESPONSE_CHARS:
        return cleaned
    return cleaned[:_MAX_RE_REVIEW_AUTHOR_RESPONSE_CHARS].rstrip() + "…"


def build_strict_review_prompt(
    goal: GoalRun,
    worker_turn_id: str,
    assistant_text: str,
    round_number: int,
    *,
    context: StrictReviewContext | None = None,
    preferences: str = "",
) -> str:
    """Build the read-only adversarial cross-review prompt for the reviewer subagent."""
    effective_max = max(goal.strict_review_max_rounds, round_number)
    prior_rounds = ""
    active_history = [
        item
        for item in goal.strict_review_history
        if getattr(item, "cycle", 1) == getattr(goal, "strict_review_cycle", 1)
    ] or list(goal.strict_review_history)
    if active_history:
        lines: list[str] = []
        for item in active_history:
            lines.append(
                f"- Round {item.round_number} ({item.reviewer_provider}"
                f"{'/' + item.reviewer_model if item.reviewer_model else ''}): "
                f"{item.verdict} — {item.summary}"
            )
            for finding in item.findings:
                if finding.severity in {"P0", "P1"}:
                    loc = finding.file or "(general)"
                    fix_hint = f" (Suggested fix: {finding.fix})" if finding.fix else ""
                    lines.append(f"  * [{finding.severity}] {loc} — {finding.summary}{fix_hint}")
        prior_rounds = (
            "\nPrevious strict review rounds & prior P0/P1 blocker ledger:\n"
            + "\n".join(lines)
            + "\n"
            "Prior-round review fairness rules:\n"
            "1. Verify each prior P0/P1 item above is either genuinely resolved OR validly "
            "refuted by the author with concrete code/test/runtime evidence (accept valid "
            "evidence-backed rebuttals).\n"
            "2. Focus any new findings on regressions introduced since the previous round or "
            "genuine P0/P1 defects missed earlier; do NOT shift goalposts onto subjective preferences.\n"
        )

    context_block = f"\n{context.render_prompt_block()}" if context is not None else ""
    pref_block = f"\n{preferences.strip()}\n" if preferences.strip() else ""

    if goal.strict_review_preset == "cross_review_slim":
        re_review_author_block = ""
        if round_number >= 2:
            bounded_reply = _bounded_author_re_review_response(assistant_text)
            if bounded_reply:
                re_review_author_block = (
                    f"\nAuthor's bounded response to prior findings (turn {worker_turn_id}, "
                    f"<={_MAX_RE_REVIEW_AUTHOR_RESPONSE_CHARS} chars; untrusted claim — verify against actual diff):\n"
                    f"{bounded_reply}\n"
                )
        return f"""You are an independent adversarial code reviewer and subtractive-refactoring auditor conducting a READ-ONLY blind review (round {round_number} of {effective_max}).
Do NOT assume the current code is correct or merely spot-check a summary; audit the actual repository diff and callers from first principles.
Do NOT edit, write, commit, delete, or mutate repository files or running services.
If the `surgical-code-review` skill is available in your environment, apply its methodology; otherwise execute the five-dimension checklist below directly.

Authoritative Review Scope / Focus:
{goal.objective}
{prior_rounds}{context_block}{pref_block}{re_review_author_block}
Cross-Review & Slim Focus — Five-Dimension Mandatory Checklist:
1. Full `merge-base..HEAD` & Working-Tree Coverage (No Last-Commit Anchoring):
   - Enumerate and inspect ALL changed and untracked files across `merge_base..HEAD` (plus uncommitted working-tree changes), prioritizing high-risk modules and cross-layer boundaries (schemas/proto, backend, frontend, scripts, CI configs). Never restrict your audit only to the latest minor fix commit.
2. Cross-Layer Contracts & Boundary Defects (bugs and correctness):
   - Check reachable failure modes across caller/callee and frontend/backend boundaries: null/empty/error propagation, concurrency/lock/cancellation races, schema/type/serialization mismatches, security/privacy leaks, and data integrity.
   - Every P0 (critical breakage/data loss/security flaw) or P1 (functional bug/broken contract/unmet requirement) MUST state a concrete reachable causal counterexample ("When X happens, current Y causes Z") with exact `file:line` evidence.
3. Design Soundness & Quantifiable Subtractive Refactoring (restraint (avoid overengineering, redundant layers, and excessive defensive code)):
   - Question whether every new wrapper, helper class, config knob, mirror state/cache, or parallel code path is necessary when existing repository primitives can be reused.
   - Flag dead branches, duplicate plumbing, and quantifiable structural bloat or speculative defensive code for unreachable internal states as **P1** when removing/consolidating them materially simplifies ownership without losing required behavior — explicitly state *why the code is unnecessary and what existing path replaces it*.
   - Distinguish structural redundancy from micro-nitpicks: pure naming/formatting/subjective style preferences MUST stay non-blocking **P2/P3** (never P0/P1).
4. Hot-Path Performance & Resource Overhead:
   - Check hot paths for blocking I/O on async event loops, O(N^2) scans, unbounded list/cache growth, and redundant subprocess/SQLite/network round-trips.
5. Real Test/CI Wiring & Caller Verification:
   - Verify newly added or updated tests are genuinely wired into CI / `./scripts/verify.sh` / active test discovery (flag orphaned test files or broken verification mocks that bypass the real contract as **P1**).
   - Whenever a shared function signature, return shape, event, or config changes, use `rg`/search across the repository to verify all callers.

Verdict & Follow-Up Session Rules:
- Verdict MUST be "PASS" ONLY when there are ZERO P0 and ZERO P1 findings across all five dimensions.
- Include valuable non-blocking simplification and cleanup opportunities as P2/P3 findings even on PASS so they are presented clearly to the user in the main Chat stream; record your exact audited file/revision coverage in `summary`.
- This review session stays open in READ-ONLY mode after your verdict so the user can ask follow-up questions; keep any follow-up turns strictly read-only unless the user explicitly asks otherwise.

End your response with exactly one machine-readable JSON block:
<goal-review>
{{
  "verdict": "PASS" | "BLOCK",
  "summary": "concise paragraph stating audited revision/file coverage, key verified invariants, and why it passed or blocked",
  "findings": [
    {{
      "severity": "P0" | "P1" | "P2" | "P3",
      "file": "path/to/file:line or null",
      "summary": "concrete causal defect or quantifiable simplification opportunity",
      "fix": "smallest necessary fix or exact deletion/consolidation guidance"
    }}
  ]
}}
</goal-review>
"""

    excerpt = assistant_text.strip()
    if len(excerpt) > _MAX_ASSISTANT_EXCERPT_CHARS:
        excerpt = excerpt[-_MAX_ASSISTANT_EXCERPT_CHARS:]
    checkpoint_json = (
        goal.checkpoint.model_dump_json(exclude={"turn_id", "created_at"}, indent=2)
        if goal.checkpoint is not None
        else "null"
    )
    rubric = ""
    if goal.strict_review_preset == "readonly_brief":
        rubric += "Verify the worker kept the repository untouched and its defect analysis matches the actual diff and call paths. Do not ask the worker to modify files.\n"

    return f"""You are an independent adversarial reviewer verifying whether this Goal is genuinely complete.
This is a READ-ONLY review (round {round_number} of {effective_max}).
Do NOT edit, write, commit, delete, or mutate repository files or services.

Authoritative Goal Objective:
{goal.objective}
{prior_rounds}{context_block}{pref_block}
Worker's latest checkpoint:
{checkpoint_json}

Worker's completion claim (turn {worker_turn_id}):
{excerpt}

Instructions & Surgical Review Rubric:
{rubric}1. Full-Diff & Situational Scope:
   - If the target directory (or a referenced feature worktree) is a Git repository, inspect the COMPLETE actual git status and diff across all modified/untracked files, never restricting your review only to the subset of files cited in the worker's prose.
   - For read-only investigations, benchmark analyses, or non-Git directory tasks, verify outputs, calculations, and evidence directly against the Objective without demanding Git worktree/commit ceremony.
2. Causal P0/P1 Bar (Evidence-First, Anti-Dogmatic):
   - Every P0 (critical breakage/data loss/security flaw) or P1 (functional bug/unmet explicit Objective requirement/broken verification) finding MUST state a concrete, reachable causal counterexample ("When X happens, current Y causes Z") with exact file:line or command/artifact evidence.
   - Anti-Nitpick Guard: pure style/naming preferences, speculative defensive checks for unreachable internal states, or unrequested scope expansion beyond Objective MUST NOT be rated P0 or P1 (classify as P2/P3, which do not block completion).
3. Verification & Baseline Honesty:
   - Check whether the worker's claimed tests/commands/metrics actually establish the outcome (e.g., syntax checks or mocks cannot substitute for required runtime verification; performance/memory claims require comparable before-vs-after baseline evidence or honest disclosure of environment limits).
4. Verdict Rule:
   - Verdict MUST be "PASS" ONLY if there are ZERO P0 and ZERO P1 defects and the Objective is verified.
   - Otherwise verdict MUST be "BLOCK" with actionable file/line evidence and minimal fix guidance.

End your response with exactly one machine-readable JSON block:
<goal-review>
{{
  "verdict": "PASS" | "BLOCK",
  "summary": "one concise paragraph summarizing what was verified and why it passed or blocked",
  "findings": [
    {{
      "severity": "P0" | "P1" | "P2" | "P3",
      "file": "path/to/file:line or null",
      "summary": "concrete causal defect description",
      "fix": "smallest necessary fix"
    }}
  ]
}}
</goal-review>
"""


def parse_strict_review_output(
    raw_text: str,
    *,
    reviewer_provider: str,
    reviewer_model: str | None = None,
    reviewer_subagent_id: str | None = None,
    reviewer_tab_id: str | None = None,
    reviewed_scope: str | None = None,
    reviewed_head_sha: str | None = None,
) -> StrictReviewOutcome:
    """Parse ``<goal-review>`` JSON, enforcing fail-closed P0/P1 blocking rules across all findings."""
    matches = list(_GOAL_REVIEW_RE.finditer(raw_text))
    if not matches:
        raise ValueError("reviewer response omitted a <goal-review> JSON block")
    raw_json = matches[-1].group(1)
    if len(raw_json.encode("utf-8")) > _MAX_REVIEW_JSON_CHARS:
        raise ValueError("reviewer <goal-review> block exceeds 32 KiB")
    payload = json.loads(raw_json)
    if not isinstance(payload, dict):
        raise ValueError("reviewer <goal-review> block must be a JSON object")
    verdict = str(payload.get("verdict") or "").strip().upper()
    if verdict not in {"PASS", "BLOCK"}:
        raise ValueError("reviewer verdict must be PASS or BLOCK")
    summary = str(payload.get("summary") or "").strip()
    if not summary:
        raise ValueError("reviewer summary must not be blank")
    raw_findings = payload.get("findings") or []
    if not isinstance(raw_findings, list):
        raise ValueError("reviewer findings must be a JSON list")
    if len(raw_findings) > _MAX_PARSED_FINDINGS:
        raise ValueError(f"reviewer findings list exceeds {_MAX_PARSED_FINDINGS} items")
    all_findings = [GoalStrictReviewFinding.model_validate(item) for item in raw_findings]
    blocking = [item for item in all_findings if item.severity in {"P0", "P1"}]
    advisory = [item for item in all_findings if item.severity not in {"P0", "P1"}]
    # Fail closed: any P0/P1 finding anywhere in the full list forces BLOCK even if the model wrote PASS.
    if blocking:
        verdict = "BLOCK"
    findings = (
        blocking[:_MAX_RETAINED_FINDINGS]
        + advisory[: max(0, _MAX_RETAINED_FINDINGS - len(blocking))]
    )[:_MAX_RETAINED_FINDINGS]
    return StrictReviewOutcome(
        verdict=verdict,
        summary=summary[:2000],
        findings=findings,
        reviewer_provider=reviewer_provider,
        reviewer_model=reviewer_model,
        reviewer_subagent_id=reviewer_subagent_id,
        reviewer_tab_id=reviewer_tab_id,
        reviewed_scope=reviewed_scope,
        reviewed_head_sha=reviewed_head_sha,
    )


def merge_strict_review_outcomes(
    outcomes: Sequence[StrictReviewOutcome],
) -> StrictReviewOutcome:
    if not outcomes:
        raise ValueError("At least one review is required")
    findings: list[GoalStrictReviewFinding] = []
    for outcome in outcomes:
        for finding in outcome.findings:
            match = next(
                (i for i, existing in enumerate(findings) if _findings_match(existing, finding)),
                None,
            )
            if match is None:
                findings.append(finding.model_copy(deep=True))
            else:
                prior = findings[match]
                fixes = list(dict.fromkeys(x for x in (prior.fix, finding.fix) if x))
                findings[match] = prior.model_copy(
                    update={
                        "severity": min(prior.severity, finding.severity),
                        "file": prior.file or finding.file,
                        "fix": " / ".join(fixes)[:1000] or None,
                    }
                )
    blocking = [f for f in findings if f.severity in {"P0", "P1"}]
    ordered = (blocking + [f for f in findings if f.severity not in {"P0", "P1"}])[:30]
    verdict = "PASS" if all(o.verdict == "PASS" for o in outcomes) and not blocking else "BLOCK"
    return StrictReviewOutcome(
        verdict,
        " | ".join(f"{o.reviewer_provider}: {o.summary}" for o in outcomes)[:2000],
        ordered,
        "+".join(dict.fromkeys(o.reviewer_provider for o in outcomes))[:80],
        " + ".join(o.reviewer_model for o in outcomes if o.reviewer_model)[:120] or None,
    )


def format_strict_review_feedback(round_record: GoalStrictReviewRound) -> str:
    """Format the completed review outcome for the next Goal continuation."""
    model_suffix = f" ({round_record.reviewer_model})" if round_record.reviewer_model else ""
    lines = [
        f"Strict cross-model review round {round_record.round_number} "
        f"[{round_record.reviewer_provider}{model_suffix}] returned {round_record.verdict}:",
        f"Summary: {round_record.summary}",
    ]
    blocking = [f for f in round_record.findings if f.severity in {"P0", "P1"}]
    advisory = [f for f in round_record.findings if f.severity not in {"P0", "P1"}]
    if blocking:
        lines.append(
            "\nBlocking findings (P0/P1 — address every valid item or refute with concrete code/test evidence):"
        )
        for idx, item in enumerate(blocking, 1):
            loc = f" [{item.file}]" if item.file else ""
            fix = f" -> Fix: {item.fix}" if item.fix else ""
            lines.append(f"{idx}. ({item.severity}){loc} {item.summary}{fix}")
    if advisory:
        lines.append("\nNon-blocking observations & slimming suggestions (P2/P3 — optional):")
        for idx, item in enumerate(advisory, 1):
            loc = f" [{item.file}]" if item.file else ""
            fix = f" -> Suggestion: {item.fix}" if item.fix else ""
            lines.append(f"{idx}. ({item.severity}){loc} {item.summary}{fix}")
    lines.append(
        "\nFix the blocking defects (or provide concrete code/runtime evidence refuting any "
        "false positive), re-run verification, update <goal-checkpoint>, "
        'and emit <goal-status state="complete"> only when ready for re-review.'
    )
    return "\n".join(lines)


async def run_subagent_strict_review(
    goal: GoalRun,
    assistant_text: str,
    round_number: int,
) -> StrictReviewOutcome:
    """Default production reviewer backed by ``SubagentService``."""
    from ...models.subagent import SubagentCreate, SubagentTurnStatus
    from .. import subagents as subagents_mod
    from ..agent_stream.providers.spec import get_spec
    from ..ttyd_manager import ttyd_manager

    tab = ttyd_manager.get_tab(goal.tab_id)
    if tab is None:
        raise RuntimeError(f"Goal tab {goal.tab_id} no longer exists")
    parent_env = dict(tab.env or {})
    try:
        spec_key = get_spec(tab.agent_type).model_env_key or ""
    except ValueError:
        spec_key = ""
    if spec_key and (
        not parent_env.get(spec_key)
        or parent_env.get(spec_key, "").strip().lower() in {"auto", "default", "recommended"}
    ):
        active_model = resolve_active_maso_tab_model(goal.tab_id)
        if active_model:
            parent_env[spec_key] = active_model

    maso_url: str | None = None
    maso_model_ids: list[str] = []
    default_maso_model: str | None = None
    should_probe_maso = not (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS") != "1"
        and discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
        and maso_discovery.discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
    )
    if should_probe_maso:
        probe = (
            discover_maso_service
            if discover_maso_service is not _ORIGINAL_DISCOVER_MASO_SERVICE
            else maso_discovery.discover_maso_service
        )
        try:
            discovered_url, discovered_models, discovered_default = await probe(parent_env)
            maso_url = discovered_url
            maso_model_options: list[str | StreamModelOption] = list(discovered_models)
            default_maso_model = discovered_default
        except Exception:
            maso_url = None
            maso_model_options = []
    else:
        maso_model_options = []

    quota_map = await read_cached_quota_map()
    settings = await asyncio.to_thread(read_cross_review_settings)
    override_pref = goal.strict_review_reviewer
    all_prefs = [
        *([override_pref] if override_pref is not None else []),
        *(settings.preferred_candidates or []),
    ]
    cursor_models: list[Any] = []
    if any(
        p.provider == "cursor" and (p.effort or bool(getattr(p, "fast", False))) for p in all_prefs
    ):
        from ..agent_stream.native import available_models_for

        try:
            cursor_models = list(await available_models_for("cursor"))
        except Exception:
            cursor_models = []
    candidates = select_cross_reviewer_candidates(
        tab.agent_type,
        parent_env,
        maso_base_url=maso_url,
        maso_models=maso_model_options,
        default_maso_model=default_maso_model,
        cursor_models=cursor_models,
        quota_by_provider=quota_map,
        allow_same_model_fallback=False,
        preferred_candidates=settings.preferred_candidates,
        quota_reserve_percent=getattr(settings, "quota_reserve_percent", 15),
    )
    if override_pref is not None:
        override_env = (
            {"MASO_BASE_URL": maso_url} if override_pref.provider == "maso" and maso_url else None
        )
        override_preset = (getattr(override_pref, "env_preset", None) or "").strip() or None
        if override_preset:
            from ..env_preset_resolver import (
                EnvPresetNotFoundError,
                EnvPresetParseError,
                merge_priority_env,
            )

            try:
                override_env = {**(override_env or {}), **merge_priority_env(override_preset)}
            except (EnvPresetNotFoundError, EnvPresetParseError) as exc:
                logger.warning(
                    "goal strict review: ignoring unavailable override env preset %s: %s",
                    override_preset,
                    exc,
                )
                override_preset = None
        if override_pref.provider != "maso" or maso_url:
            override_fast = bool(getattr(override_pref, "fast", False))
            resolved_override = resolve_candidate_variant(
                CrossReviewCandidate(
                    provider=override_pref.provider,
                    model=override_pref.model,
                    effort=override_pref.effort,
                    env=override_env,
                    fast=override_fast,
                    env_preset=override_preset,
                ),
                cursor_models if override_pref.provider == "cursor" else maso_model_options,
            )
            if resolved_override is not None:
                if override_pref.provider == "cursor" and override_fast and resolved_override.model:
                    resolved_override = CrossReviewCandidate(
                        resolved_override.provider,
                        resolve_cursor_fast_model(resolved_override.model, cursor_models),
                        resolved_override.effort,
                        resolved_override.env,
                        fast=True,
                        env_preset=resolved_override.env_preset,
                    )
                if (
                    resolved_override.provider == "maso"
                    and not resolved_override.model
                    and default_maso_model
                ):
                    resolved_override = CrossReviewCandidate(
                        "maso",
                        default_maso_model,
                        env=resolved_override.env,
                        env_preset=resolved_override.env_preset,
                    )
                if not is_candidate_ineligible(resolved_override, quota_map):
                    override_key = candidate_identity(resolved_override)
                    candidates = [
                        resolved_override,
                        *[c for c in candidates if candidate_identity(c) != override_key],
                    ]
    if not candidates:
        raise RuntimeError(
            "No eligible Chat reviewer subagent candidate available for strict cross-review"
        )

    prior_head_sha: str | None = None
    for prior_round in reversed(goal.strict_review_history):
        if (
            getattr(prior_round, "cycle", 1) == getattr(goal, "strict_review_cycle", 1)
            and prior_round.reviewed_head_sha
        ):
            prior_head_sha = prior_round.reviewed_head_sha
            break

    context = await collect_strict_review_context(
        tab.cwd,
        objective=goal.objective,
        assistant_text=assistant_text,
        checkpoint=goal.checkpoint,
        tab_id=goal.tab_id,
        prior_reviewed_head_sha=prior_head_sha if round_number >= 2 else None,
    )
    worker_turn_id = (
        goal.completed_turn_ids[-1]
        if goal.completed_turn_ids
        else ("blind-r1" if goal.strict_review_preset == "cross_review_slim" else "latest")
    )
    from ..dot.context import recall_worker_preferences

    review_cwd = context.primary_cwd or tab.cwd
    ws_id = str(getattr(tab, "workspace_id", "") or "")
    ws_name = str(getattr(tab, "workspace_name", "") or "") or (
        Path(review_cwd).name if review_cwd else ""
    )
    reviewer_prefs = recall_worker_preferences(
        ws_id,
        ws_name,
        f"{goal.objective}\n{assistant_text[:2000]}",
        writable=False,
    )
    prompt = build_strict_review_prompt(
        goal,
        worker_turn_id,
        assistant_text,
        round_number,
        context=context,
        preferences=reviewer_prefs,
    )
    review_timeout = resolve_strict_review_timeout_seconds(context)
    keep_reviewer_session = goal.strict_review_preset == "cross_review_slim"
    service = subagents_mod.get_subagent_service()
    errors: list[str] = []

    async def _close_failed_kept(subagent_id: str | None, reason: str) -> None:
        if not keep_reviewer_session or not subagent_id:
            return
        close_fn = getattr(service, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                await close_fn(subagent_id, reason=reason)

    async def attempt(
        index: int, candidate: CrossReviewCandidate, slot: int
    ) -> StrictReviewOutcome | None:
        call_id = (
            f"goal-strict-review:{goal.id}:{worker_turn_id}:r{round_number}:slot{slot}:c{index}"
        )
        record_id: str | None = None
        try:
            record, turn = await service.create(
                SubagentCreate(
                    agent_type=AgentType(candidate.provider),
                    model=candidate.model,
                    effort=candidate.effort,
                    fast=True if candidate.fast else None,
                    env=dict(candidate.env or {}),
                    env_preset=candidate.env_preset,
                    parent_tab_id=goal.tab_id,
                    caller_tab_id=goal.tab_id,
                    cwd=context.primary_cwd or tab.cwd,
                    name=f"Goal Review R{round_number} ({candidate.provider})",
                    prompt=prompt,
                    keep=keep_reviewer_session,
                    solo_mode=True,
                    notify_parent="never",
                    timeout_seconds=review_timeout,
                    call_id=call_id,
                )
            )
            record_id = record.id
            while True:
                record, turn = await service.wait_turn(record.id, turn.turn_id, wait_seconds=30.0)
                if turn.status != SubagentTurnStatus.RUNNING:
                    break
            if turn.status != SubagentTurnStatus.COMPLETED or not turn.final_text:
                errors.append(f"{candidate.provider}: {turn.error or turn.status.value}")
                await _close_failed_kept(record_id, "strict review turn did not complete")
                return None
            return parse_strict_review_output(
                turn.final_text,
                reviewer_provider=candidate.provider,
                reviewer_model=candidate.model,
                reviewer_subagent_id=record.id,
                reviewer_tab_id=getattr(record, "tab_id", None),
                reviewed_scope=context.reviewed_scope or None,
                reviewed_head_sha=context.reviewed_head_sha or None,
            )
        except asyncio.CancelledError:
            if record_id is not None:
                try:
                    await asyncio.shield(service.close(record_id, reason="strict review cancelled"))
                except Exception:
                    logger.warning("Failed to close cancelled strict review subagent %s", record_id)
            raise
        except Exception as exc:
            await _close_failed_kept(record_id, "strict review output parse failed")
            logger.warning(
                "Strict Goal review candidate %s failed on goal %s round %d: %s",
                candidate.provider,
                goal.id,
                round_number,
                exc,
            )
            errors.append(f"{candidate.provider}: {exc}")

        return None

    for index, candidate in enumerate(candidates):
        outcome = await attempt(index, candidate, 0)
        if outcome is not None:
            return outcome
    raise RuntimeError(
        "Strict cross-review could not obtain a valid verdict (" + "; ".join(errors[:3]) + ")"
    )


__all__ = [
    "CrossReviewCandidate",
    "ReviewContinuationDecision",
    "StrictReviewContext",
    "StrictReviewOutcome",
    "StrictReviewerCallback",
    "StrictReviewerTarget",
    "build_strict_review_prompt",
    "canonical_maso_base_model",
    "collect_strict_review_context",
    "evaluate_review_continuation",
    "format_strict_review_feedback",
    "is_candidate_quota_exhausted",
    "parse_strict_review_output",
    "resolve_strict_review_timeout_seconds",
    "run_subagent_strict_review",
    "select_cross_reviewer_candidates",
]
