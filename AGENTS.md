# Claude Hub - Agent Entry Guide

> `AGENTS.md` and `CLAUDE.md` must remain byte-identical in the same commit.

Stack: Vue 3/TypeScript/Vite/Pinia, Python 3.11+/FastAPI, ttyd/tmux (`pnpm`, `uv`).

## Mandatory workflow

**Never develop directly on `main`. Every code, test, UI, doc, review, experiment, and managed workspace task uses an isolated feature worktree.**

1. Start from clean `main` (fetch/sync; preserve local state). Put linked worktrees directly under `~/claude_hub_worktree/` (`~/claude_hub` is the sole primary checkout; worktrees beside it, under `/tmp`, or in another project are forbidden): `git worktree add ~/claude_hub_worktree/<slug> -b codex/<feature> main`.
2. Work only in that checkout; if you accidentally edit `main`, stop and preserve changes before transferring to a worktree. Frontend changes require a dedicated worktree dev/review server on its own port; stop it before merging or leaving.
3. Before relocating/removing a worktree, inspect Git status (preserve dirty, untracked, and needed ignored state) and verify no process, tmux, dev server, or browser test uses it. Use `git worktree move` (never `mv`); use `git worktree remove` only when proven disposable.
4. Update `CHANGELOG.md` for meaningful changes and add a working log for significant work. Deliver branch/SHA, checks/results, and unverified risks.
5. Merge to `main` only after validation and review/approval, then push `main`; independent-branch requests stop at branch delivery.

## Hard boundaries

- Do not stop/restart primary Hub on 5173/8173. Feature backends must not write `~/.claude_hub/workspaces` or use default tmux; set isolated runtime homes and `tmux -L` before backend imports.
- Do not delete/reset/overwrite unrelated/untracked files. Protected unless in scope: `.cursor/`, `tasks/`, `tmp_remote_media/`, captured `*.log`, `abl_*.json`, `nccl_*`, `pure_pytorch_*`, `run_*.sh`, `summarize_mem*.py`, `sweep_*.sh` (age or merged branch does not authorize cleanup).
- No recursive scans of `/`, `/Users`, all home, or all volumes; use bounded `git ls-files`, `rg --files`, and targeted reads (stop on macOS privacy denial).
- CodeGraph is explicit opt-in only for the current request; do not load, inspect, initialize, or sync it implicitly.
- One writer per owned scope; research/review are read-only. Parallel writers require independent files and isolated worktrees/resources (Git does not isolate main service, shared DBs, ports, tmux, or external resources).

## Validation and commits

- Run `./scripts/verify.sh all` before handoff (`--help` for targets; `backend-types` includes tests; CI shares this entry point; see [validation](CONTRIBUTING.md#5-run-validation)); report each result and unrun checks.
- Independently review and fix actionable findings. Stage explicitly and run `./scripts/verify.sh check-staged` before committing; merges follow [fixed-merge review](CONTRIBUTING.md#reviewing-a-fixed-merge).
- Conventional commits: `feat:`, `fix:`, `docs:`, `style:`, `refactor:`, `test:`, `chore:`, `ci:`. Never use `pnpm lint` for read-only review (it writes fixes).

## Task and agent entry points

- **Task Graph / TaskMailbox**: [docs/TASK_GRAPH.md](docs/TASK_GRAPH.md) (primary: `claude-hub task`). Registration records work; it does not dispatch it.
- Main and linked worktrees share the same Hub Workspace; execution cwd is separate. Workspace tasks and `session create` default to isolated, task-scoped ephemeral Chat sessions (auto-reclaimed).
- Prefer `claude-hub task run` (`task create` + `task start`) or `claude-hub dot delegate`. Explicit feature-worktree sessions require `--agent-type claude`, `--cwd .`, and `--env-preset NAME_OR_ID` (any built-in preset or saved custom preset).
- Never delete sessions you do not own or apply managed cleanup to initiator-owned records; retain independent review and human acceptance.

## Load on demand

- Read only the narrowest relevant source; consult `<cmd> --help`, `claude-hub task context`, and `claude-hub lessons context --query` instead of expanding this entry doc.
- Snapshots/summaries are caches: verify current task/report records and Git state before acting; never treat them or worker claims as acceptance evidence.
- References: [Entry-doc reference details](docs/AGENT_WORKFLOW.md#entry-doc-reference-details) (five-layer map, session command, delegation, focused navigation) and [Agent workflow](docs/AGENT_WORKFLOW.md) (execution, change boundaries, pitfalls).
