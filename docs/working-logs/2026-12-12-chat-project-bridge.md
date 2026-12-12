# Chat ↔ Workspace: project handoff

## Quick start

1. Register a local Workspace at the directory where ordinary Chats start.
2. On an existing Chat, open **Link project**, choose its Workspace and save a
   short project name, e.g. `130B`. Do the same for `Omni` on another Chat.
   A project is a Workspace-scoped label, not a repository, another runtime,
   or a new Task.
3. Start an ordinary Chat at the same root and mention **one** of those names,
   or reference a linked Chat via `?tab=<id>`. The matching Chat can read recent
   reply excerpts from explicitly linked sources. To contribute its own replies,
   explicitly save its project. Merely sharing a directory does not publish
   existing discussions.
4. Click the Workspace name above the conversation, expand **Project Chats**
   and reopen the same Chat, or use **+ New Chat** to start a blank, sharing
   Chat in the selected project. It keeps the provider's normal permission
   checks. No message is sent automatically.
5. **Sharing** indicates a named source. Select **Auto** to clear the override
   or **Unlink** to stop future project sharing and injection. Neither can
   retract context already delivered to a provider. For unrelated work use
   a fresh Chat; switching projects does not reset the provider conversation.

## Boundaries

- `chat_link` lives in the existing tab snapshot, separate from `workspace_id`,
  role, provider conversation and managed session. No worktree moves, Task
  creation, execution handoff, or changes to sidebar eligibility. Existing tabs
  default to automatic; invalid preferences fail closed. Duplicate and fork
  copy the preference, not a managed identity.
- Automatic Workspace selection requires one local root matching the Chat
  directory after lexical normalization (`~`, `.` and `..`). For symlink
  aliases, a different repo or a linked worktree, choose explicitly.
  A `?tab=` reference uses the source's current assignment, ignoring an old
  automatic hint after a directory change. Unlinked references are ignored;
  references to another Workspace prevent automatic selection.
  Project names are case-insensitive within a Workspace. Conflicting matches
  leave the Chat unclassified; a manual selection wins. A parent can supply
  context to a linked child without transferring permissions or publishing
  the child's output.
- Only manually assigned, named project Chats contribute reply excerpts,
  including archived sources. Unclassified Chats never form a shared pool.
  `GET /api/tabs/archived` shows saved manual assignments. To stop sharing
  without restoring the Chat, send `{"mode":"off"}` to
  `PUT /api/tabs/{tab_id}/chat-link`. New assignments require an active Chat.
  Dot, Feishu-bound tabs, terminals, managed sessions and subagents are not
  sources. Chat excerpts are untrusted observations, not approved decisions
  or instructions. Masking known credential patterns cannot make an arbitrary
  conversation safe to share: leave sensitive work unlinked.
- Local Chat handoff checks up to 12 recent source Chats and uses at most
  four dated reply previews (160 characters each), with source tab IDs.
  Bot bindings and batch stream summaries are read off the event loop.
  Sharing is checked again after the stream read. A provider that discards a
  cancelled turn gets its missing update on retry. A read timeout skips the handoff; a
  non-loopback MASO service does not receive local project context.
- The existing local maintenance Resident can consult the scoped read-only
  activity endpoint. Its input is limited to 12 dated excerpts from up to
  32 recently created source Chats. No new schedule, automatic enabling,
  master-mode orchestration or remote reporting is introduced.

## Verification

`backend/tests/test_chat_links.py` exercises creation, duplication, storage
reload, ambiguous matches, cross-workspace exclusion, opt-out during a read,
failed persistence, inherited scope and real stream-to-provider and Resident
projections. `frontend/tests/browser_project_chats.py` covers project changes,
sidebar retention, Workspace navigation, creation and mobile reset in the SPA
with mocked requests.
The feature does not migrate historical Chats, infer Git patch equivalence, or
maintain an authoritative release manifest.
