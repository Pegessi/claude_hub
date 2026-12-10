# Progressive context disclosure for Turn 1 and Step 1

## Problem

Every Claude Hub Chat and managed worker started with a large fixed payload and was then
told to read a large derived file before its first edit:

- `<claude_hub_instructions>` carried 6,185 B of procedural guidance and command tours.
- A workspace Task assignment added 2.7 KB (reviewed) to 7.9 KB (autonomous complex) of
  process prose, including a duplicated report/curl/`call_id` essay and a second copy of
  the execution policy.
- The assignment, bootstrap, review and recovery prompts all said to read
  `snapshot.md` first. The `claude_hub` workspace rendered 69 KB (~23 K tokens) at the
  time of measurement; another active workspace rendered 94 KB.
- `AGENTS.md` (and byte-identical `CLAUDE.md`) injected 8,086 B of project detail that is
  already maintained in `docs/`.

Attention quality degrades when a session opens with tens of thousands of tokens of
mostly static procedure, and most of that text is not needed before the first action.

## What changed

### State summary instead of an eager file read

`render_workspace_state_summary()` (`backend/claude_hub/services/workspace_snapshot.py`)
renders at most three active-task one-liners plus status counts, capped at 420 B. Task
assignments inline that summary and their own `status`, `review_cycle`, dependency
blockers and uncertain-delivery count. Every prompt that previously said "read the state
snapshot first" now labels the file as on-demand cross-task history, or drops the path
entirely in bootstrap prompts.

### A bounded snapshot file

The derived `snapshot.md` keeps its heading, committed `Source SHA-256`, ownership,
blockers, latest report state, next step and `--brief` pointers, but renders 10 tasks
instead of 32, 12 agents instead of 24, uses shorter excerpts and enforces a 24 KB hard
ceiling. When the ceiling binds, agent lines are trimmed before task sections so active
work keeps priority, the `Tasks shown`/`Agents shown` headers count the sections actually
rendered, and an explicit notice says how many active tasks the size budget omitted. A
multi-byte (CJK) regression test and a randomized render check assert the ceiling, the
counts and the active-first order. The board, Feishu cards and CLI still read the same path.
A review round caught that the first version under-counted the `\n\n` separators and never
reserved the footer or omission notice, so a crowded multi-byte workspace could still exceed
24 KB; the renderer now re-renders and drops sections until the exact ceiling holds, and the
CJK regression test fails without that loop.

### Crisp runtime guidance

`HUB_RUNTIME_GUIDANCE`, `EXECUTION_POLICY`, the interactive-question system prompt and the
bootstrap prompts were rewritten around capability plus guardrails: task-id sourcing,
Goal scope, execution control, contract-first disjoint fan-out, tool batching, reporter-key
secrecy, lessons-on-demand, schedule boundaries, provider-native cron prohibition, human
acceptance. Per-command tours and the multi-line curl essay moved to `--help`; the CLI now
documents `--acked-call-id` and retry semantics for `session report`.

### Entry docs as a map

`AGENTS.md`/`CLAUDE.md` keep the mandatory worktree workflow, hard boundaries, validation
gate and task entry points, and moved the five-layer map, session-command detail and
navigation index into
[docs/AGENT_WORKFLOW.md#entry-doc-reference-details](../AGENT_WORKFLOW.md#entry-doc-reference-details).

## Measurements

Method: `python scripts/measure_prompts.py --json ...` renders the real builder output
from this checkout with a temporary runtime home; token counts use `cl100k_base`. The
snapshot comparison renders the same synthetic 40-task/18-agent state through the previous
and current `render_workspace_snapshot` implementations.

| Block | Before | After | Delta |
| --- | ---: | ---: | ---: |
| `AGENTS.md`/`CLAUDE.md` (harness-injected) | 8,086 B / 1,904 tok | 4,464 B / 1,089 tok | -44.8% |
| `<claude_hub_instructions>` runtime guidance | 6,185 B / 1,329 tok | 4,334 B / 947 tok | -29.9% |
| — of which `EXECUTION_POLICY` | 1,802 B / 335 tok | 1,462 B / 296 tok | -18.9% |
| Subagent runtime guidance | 5,173 B / 1,080 tok | 3,819 B / 828 tok | -26.2% |
| Interactive-question system prompt | 1,259 B / 277 tok | 915 B / 204 tok | -27.3% |
| Worker bootstrap (resident Chat) | 1,780 B / 406 tok | 1,133 B / 253 tok | -36.3% |
| Assignment: reviewed + complex | 2,724 B / 580 tok | 2,841 B / 643 tok | +4.3% (carries the inline state now) |
| Assignment: autonomous + complex | 7,898 B / 1,601 tok | 5,806 B / 1,240 tok | -26.5% |
| Cold hard-recovery (autonomous, iter 1) | 2,938 B / 621 tok | 3,065 B / 686 tok | +4.3% (carries report state) |
| Turn-1 total, reviewed + complex task | 20,538 B | 15,182 B | -26.1% |
| Turn-1 total, autonomous + complex task | 25,712 B | 18,147 B | -29.4% |

Turn-1 totals include the lesson (1,200 char) and worker-preference (1,900 B) caps and one
injected entry doc. Provider system prompts, MCP/tool schemas and skill indexes are
provider-owned and not rendered by this script.

Step-1 workspace context:

| Read | Before | After |
| --- | ---: | ---: |
| Eager full `snapshot.md` on every assignment | 69,442 B / 23,025 tok (live `claude_hub` file) | not requested; 185 B / 60 tok inline summary |
| Bounded snapshot, only when cross-task history is needed | n/a | <= 24,000 B (measured 16,704 B / 4,524 tok for a 40-task synthetic state that previously rendered 77,682 B / 22,689 tok) |

## Validation

- `./scripts/verify.sh all`: 9/9 targets pass (docs, checkout-safety, backend-format,
  backend-types, backend-tests 9,065 tests, frontend-lint, frontend-types,
  frontend-tests, frontend-build). `./scripts/verify.sh check-staged`: pass.
- Two shell-environment artifacts of the authoring host had to be neutralized; neither is
  repository state, and each failure reproduces identically on the pre-change commit:
  - `FORCE_COLOR=3` in the invoking shell makes pytest colorize stderr, so
    `test_ci_health.py` cannot find its `ERROR: ` line. Unsetting the color variables fixes it.
  - A stray empty `/tmp/.git` directory makes every `/tmp`-based test workspace fail the
    "provably non-Git directory" probe in `test_flow_contract_and_roleless.py`. Moving it
    aside for the run fixed it; it was restored afterwards. The repository's own verify
    runtime lives under `/tmp`, which is why the sharded target was affected.
- Focused suites: `test_context_budget`, `test_agent_execution_policy`,
  `test_workspace_snapshot`, `test_workspace_orchestrator_contract`,
  `test_flow_contract_and_roleless`, `test_goal_prompt_scope`, `test_dot_guidance`,
  `test_provider_question_protocol`, `test_task_graph_docs_contract`,
  `test_cli_reuse_lifecycle`, `test_cli`, `test_task_mailbox_report_intake`,
  `test_workspaces`, `test_subagents`, `test_hard_recovery`.
- `cmp AGENTS.md CLAUDE.md`, `python3 -I scripts/check_ai_metrics.py --root .`,
  `./scripts/verify.sh docs`.
- `./scripts/check_public_history.py` requires `--patterns <catalog outside the
  worktree>`; no private catalog exists in this workspace, so the check could not run here.
  The staged diff was scanned for product, customer and credential identifiers before the
  commit instead.

## Risks and follow-ups

- A worker that needs another task's history now performs one explicit lookup instead of a
  free full read. Assignments carry their own status/blockers/uncertain-delivery state and
  cold recovery carries the latest report and blocking feedback, so the lookup is only for
  genuine cross-task coordination.
- Snapshot omissions are counted in the file (`N more task(s) omitted by the size budget`).
  Consumers that expected every task in the file must use `claude-hub task status` per task.
- Provider-side payloads (system prompt, tool schemas, skill index) still dominate a real
  first turn; they are outside this repository and tracked separately.
