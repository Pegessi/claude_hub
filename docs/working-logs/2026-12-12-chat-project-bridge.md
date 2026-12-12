# Chat ↔ Workspace: project handoff

## Quick start

1. Register a local Workspace at the directory where ordinary Chats start.
2. On an existing Chat, choose its Workspace and type a short project name, for
   example `130B`. Do the same for `Omni`. A project is a Workspace-scoped
   label, not a repository, another runtime, or a new Task.
3. Start an ordinary Chat at the same root and mention **one** of those names,
   or reference a linked Chat via `?tab=<id>`. The matching Chat can read recent
   reply excerpts from explicitly linked sources. Use the Workspace view to
   reopen the same Chat. To contribute its own replies, explicitly select its
   project. Merely sharing a directory does not publish existing discussions.
4. Choose a different project to correct a match, choose automatic to clear
   the override, or turn association off. Turning it off stops future sharing;
   it cannot retract context already delivered in earlier turns.

## Boundaries

- `chat_link` lives in the existing tab snapshot, separate from `workspace_id`,
  role, provider conversation and managed session. No worktree moves, Task
  creation, execution handoff, or changes to sidebar eligibility. Existing tabs
  default to automatic; invalid preferences fail closed. Duplicate and fork
  copy the preference, not a managed identity.
- Automatic Workspace selection requires one local root matching the Chat
  directory. This deliberately avoids claiming everything below a broad home
  directory. For a different repo or linked worktree, choose explicitly.
  Project names are case-insensitive within a Workspace. Conflicting matches
  leave the Chat unclassified; a manual selection wins. A parent can supply
  context to a linked child without transferring permissions or publishing
  the child's output.
- Only manually assigned, named project Chats contribute reply excerpts,
  including archived sources. Unclassified Chats never form a shared pool.
  Dot, Feishu-bound tabs, terminals, managed sessions and subagents are not
  sources. Chat excerpts are untrusted observations, not approved decisions
  or instructions. Masking known credential patterns cannot make an arbitrary
  conversation safe to share: leave sensitive work unlinked.
- The existing local maintenance Resident can consult the scoped read-only
  activity endpoint. Its input is limited to 12 dated excerpts from up to
  32 recently created source Chats. No new schedule, automatic enabling,
  master-mode orchestration or remote reporting is introduced.

## Verification

`backend/tests/test_chat_links.py` exercises the actual tab routes and storage
reload, ambiguous roots and project matches, cross-workspace exclusion, opt-out,
failed persistence, inherited scope and a real stream-to-Resident projection.
The feature does not migrate historical Chats, infer Git patch equivalence, or
maintain an authoritative release manifest.
