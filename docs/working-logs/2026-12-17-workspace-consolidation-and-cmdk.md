# Working Log: Workspace Consolidation, Hot/Dormant Chat Tiering, Cmd+K Search, and Approval Cleanup

- **Date**: 2026-12-17
- **Branch**: `feat/9-3-cmd-k-1e1eb6d6` (based cleanly on `main` at `f429de827`)
- **Worktree**: linked worktree for `feat/9-3-cmd-k-1e1eb6d6`

## Goal and Scope Boundaries

Build a clean, modular consolidation of Claude Hub's manual chat and workspace navigation directly on top of `main`, explicitly excluding InfoWall demand-picker coupling (`DemandPicker.vue` / `WorkspaceDemands.vue`), `streams.sqlite3` database splitting, and Python `Flow` SDK additions.

## Key Changes by Module

1. **Top Bar Cleanup and Hot/Dormant Chat Tiering**
   - `frontend/src/utils/managedChatSurface.ts`, `frontend/src/stores/terminal/index.ts`, `frontend/src/features/terminal/components/TabBar.vue`: Exclude workspace internal role tabs and sub-agents from the main top bar and manual chat list; cap the top bar to at most 15 hot tabs (pinned, active/working, awaiting input, unread, or active within the configured hot window, default 48 hours) and display a compact dormant summary pill.
   - `frontend/src/features/chat/sidebar/ChatSidebar.vue`, `frontend/src/utils/chatGroups.ts`: Group manual chats by attributed workspace (falling back to working directory), add an adjustable hot-window threshold selector (`24h` / `48h` / `7d` / `全部`), fold idle manual chats into per-workspace collapsible dormant drawers with click-to-wake and single/bulk archive (`POST /api/tabs/bulk-archive`).
   - `frontend/src/features/workspace/components/WorkspaceAgentStatus.vue`, `frontend/src/features/workspace/WorkspacePage.vue`: Collapse workspace background/system sessions behind an on-demand troubleshooting toggle on the main workspace page while preserving standalone component behavior.
   - `backend/claude_hub/services/feishu_triage_cleanup.py`, `backend/claude_hub/api/tabs.py`, `backend/claude_hub/services/workspace_manager/_workspaces.py`: Automatically archive completed, unpinned Feishu `/ai` and realtime triage chats after 2 hours of inactivity while keeping complete searchable history.

2. **Multi-Repo Workspace Attribution and Lossless Workspace Merge**
   - `backend/claude_hub/services/workspace_identity.py`, `backend/claude_hub/models/schema_domains/workspaces.py`, `backend/claude_hub/models/schema_domains/terminal.py`: Add `member_paths` to workspaces, auto-discover `<workspace>/repos/*` symlink targets and linked Git worktrees, prevent broad parent directories (e.g., `~`) from absorbing unrelated child paths, and compute read-only display attribution (`display_workspace_id`, `display_workspace_name`) for manual tabs without mutating runtime ownership.
   - `backend/claude_hub/services/workspace_manager/workspaces/merge.py`, `backend/claude_hub/api/workspaces.py`, `backend/claude_hub/cli/commands/workspaces.py`: Provide `--dry-run` / `--apply` workspace merging (`POST /api/workspaces/merge` and `claude-hub workspace merge`) that re-parents tasks, sessions, reports, tabs, mailbox events, feedback lessons, and stream namespaces while preserving each task/session's exact `cwd` and Git repository isolation.

3. **Lightweight SPA `Cmd+K` Global Search**
   - `backend/claude_hub/api/search.py`: Query in-memory tabs/tasks/reports and perform bounded recent-event scanning over the existing `storage.sqlite3` (no separate database) for active, dormant, and archived chats, tasks, Git branches/worktrees, and MR/Arena links.
   - `frontend/src/components/QuickSearchModal.vue`, `frontend/src/utils/quickSearch.ts`, `frontend/src/App.vue`, `frontend/src/stores/appStore.ts`: Global `Cmd+K` / `Ctrl+K` modal with SPA-only navigation (no `window.location.assign`), waking dormant chats or unarchiving archived sessions in place.

4. **Review Backlog Reduction and In-Chat Background Task Dispatch**
   - `backend/claude_hub/services/workspace_manager/readonly_completion.py`, `backend/claude_hub/services/task_transitions.py`, `backend/claude_hub/services/workspace_manager/_review.py`: Auto-transition read-only / no-code-change tasks to `done` upon `review_passed` and release their session slot; provide `POST /api/workspaces/tasks/bulk-cleanup-review` for batch cleanup of stale, merged, or read-only review tasks.
   - `frontend/src/features/chat/sidebar/WorkspacePendingApprovals.vue`, `frontend/src/composables/usePendingApprovals.ts`, `frontend/src/features/workspace/components/WorkspaceHeader.vue`: Render compact 3-line pending-approval cards per workspace (repo/branch and diff summary, self-check/review verdict, MR/Arena link with inline approve/reject buttons) plus bulk historical review cleanup.
   - `backend/claude_hub/api/tabs.py`, `frontend/src/features/chat/components/ChatBackgroundDispatchButton.vue`, `frontend/src/features/chat/components/ChatBackgroundTasksBar.vue`: One-click in-chat background task dispatch carrying recent conversation summary, workspace, and `cwd`, with a compact in-chat status strip.
   - `backend/claude_hub/services/task_verifier.py`, `backend/claude_hub/services/workspace_manager/subagent_review.py`: Sub-repo-aware deterministic pre-review verification resolving linked worktrees back to their primary repository profile before falling back to the workspace root.

## Review Rework Hardening (Cycle 2)

- **Workspace merge safety & `ensure_workspace` consistency (`merge.py`, `lifecycle.py`, `_base.py`)**: Reject `merge_workspaces(dry_run=False)` when any source session is actively working; detach migrated sessions via `stop_session_stream` without deletion-fencing so live tailers rebind cleanly to the target workspace incarnation; migrate SQLite `documents`/`document_rows` under `workspaces/<src>/agent_streams/*` (`.cursor.json`, `.edit-bak`), on-disk `agent_streams/*` and `task_records/*` sidecars, and `scheduled_tasks.workspace_id` before `retire_namespace`; make LOCAL non-duplicate `ensure_workspace` fall back to `find_workspace_for_local_path` for `member_paths`/`repos/*` matches so merged sub-repos are not re-created.
- **CLI workspace ranking (`cli/commands/common.py`, `workspace_identity.py`)**: Rank implicit-workspace CLI matches via `local_path_match_rank` so primary `workspace.path` matches deterministically outrank `member_paths`/`repos/*` matches before merge, while equal-rank ties continue to fail closed.
- **Read-only completion & review cleanup parity (`readonly_completion.py`)**: Restrict untracked file inspection (`-uall`) to dedicated task worktrees and use `-uno` on shared primary checkouts so pre-existing untracked directories do not block read-only auto-completion; route both `auto_complete_readonly_task_if_eligible` and `bulk_cleanup_review_tasks` through full DONE slot/reviewer/record/lesson/retirement/dispatch cleanup matching `_task_updates.py`; require `review_completed_at` or `review_skipped_at` before bulk cleanup closes read-only tasks.
- **Workspace-group sidebar drag & tab attribution parity (`chatGroups.ts`, `stores/terminal/index.ts`, `api/tabs.py`)**: Support `ws:<id>` workspace-attributed groups in `canDropChatInGroup`, `moveCwdGroup`, and `reorderChatWorkspace`, and populate `display_workspace_id` in `duplicate_tab`, `fork_tab`, and `_switch_tab_env_locked`.

## Pre-Merge Safety Hardening (Cycle 3)

- **Task `cwd` & `auto_worktree` merge invariants (`merge.py`)**: When backfilling `cwd = src_ws.path` on tasks with empty `cwd` and `worktree_path` (from a distinct source root), clear `auto_worktree=False` so subsequent `start_task` / `update_task` calls never hit the `auto_worktree=True` + explicit `cwd` mutual-exclusion error; preserve `auto_worktree=True` when merging a duplicate workspace with the same canonical root or a task that already owns a dedicated `worktree_path`, and backfill `cwd = task.worktree_path` when `worktree_path` is set with `auto_worktree=False`.
- **Broad-parent merge fail-closed boundary (`merge.py`)**: Even when `is_broad_parent_workspace_path(src_ws.path)` is true (e.g. `~`), preserve `cwd = src_ws.path` (and `auto_worktree=False`) on tasks with no explicit `cwd`/`worktree_path` while continuing to omit broad paths from `target.member_paths`; historical tasks retain accurate provenance and can still be closed/accepted, while attempting to start them without an explicit valid repo `cwd` fails closed at `start_task` instead of silently running inside `target.path`.
- **`FeedbackAutomationStore` compatibility (`merge.py`)**: Migrate source `feedback/chat-corrections/chat-*.json` evidence into `target` with updated `workspace_id` (preserving mtime) and sanitize `target`'s `feedback/automation.json` `scan_cursor` if it points outside `target`, keeping circular `bisect_right` scanning compatible with moved `task_records`.
- **Public-history hygiene**: Scrubbed internal domain/repo/user fixture strings from tests, UI hints, and search URL regexes so `scripts/check_public_history.py` passes cleanly across the entire branch history.

## Verification

- `./scripts/verify.sh all`: 9/9 standard targets passed (`docs`, `checkout-safety`, `backend-format`, `backend-types`, `backend-tests`, `frontend-lint`, `frontend-types`, `frontend-tests`, `frontend-build`).
- Isolated preview server verification against a lightweight read-only snapshot of local Hub metadata on `127.0.0.1:18174` with `CLAUDE_HUB_SAFE_PREVIEW=1` (zero mutation to production `:8173` or `~/.claude_hub/`).
