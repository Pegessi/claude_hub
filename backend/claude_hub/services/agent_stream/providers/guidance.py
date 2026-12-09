"""Pure prompt guidance formatting shared by native provider transports.

This module owns no session state. The transport decides when guidance is
injected and passes its compatibility constants into the formatting helpers.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from ...agent_execution_policy import EXECUTION_POLICY, SUBAGENT_EXECUTION_POLICY

# Interactive question protocol guidance (chat "no timeout").
#
# Claude and Cursor run each chat turn as a one-shot ``--print`` subprocess.
# In non-interactive mode the CLI cannot render an interactive prompt, so when
# the agent calls AskUserQuestion/AskQuestion the CLI immediately auto-declines
# it with a placeholder tool_result ("Answer questions?" for Claude; a
# "skipped" notice for Cursor). The agent reads that placeholder as "the user
# declined" and ends the turn — the perceived "timeout". This guidance teaches
# the agent to interpret the placeholder as "still pending in the UI — wait",
# so the card stays live and the agent continues when the user's follow-up
# answer arrives.
#
# Claude receives it via ``--append-system-prompt`` (clean, not part of the
# user message). Cursor's CLI has no system-prompt flag, so the guidance is
# prepended to the prompt wrapped in sentinel markers; the adapter strips the
# sentinel block when normalizing user messages so it never reaches the
# persisted transcript or the UI.
QUESTION_PROTOCOL_GUIDANCE = (
    "INTERACTIVE QUESTION PROTOCOL (Hub UI): When you call an interactive "
    "question tool (AskUserQuestion or AskQuestion), the question is rendered "
    "as an interactive card in the user's Hub interface and the user will "
    "answer by clicking it. In this non-interactive transport the tool may "
    "return a placeholder result (such as 'Answer questions?' or a 'skipped' "
    "notice) instead of the real answer. This placeholder means the question "
    "is STILL PENDING in the UI — it does NOT mean the user declined, "
    "dismissed, or skipped it. When you see this placeholder: (1) do NOT say "
    "the user declined, dismissed, ignored, or skipped the question; (2) do "
    "NOT re-ask, choose a default, or proceed without the answer; (3) end "
    "your turn with one short neutral line such as 'I've made my selection "
    "above — waiting for your choice.' and stop. The user's real answer will "
    "arrive as a follow-up message; continue from it then. "
    "Prefer this tool over an open question in prose: when the user has to "
    "decide something (which approach, which scope, whether to proceed), "
    "call it with 2–4 concrete options, give each option a one-line "
    "description of its tradeoff, and put '(Recommended)' at the end of the "
    "option you suggest. Do not end a report with a prose question the card "
    "could carry."
)

_HUB_QUESTION_PROTOCOL_START = "<<<HUB_QUESTION_PROTOCOL_V1>>>"
_HUB_QUESTION_PROTOCOL_END = "<<<END_HUB_QUESTION_PROTOCOL_V1>>>"


_HUB_IMAGE_ATTACHMENT_START = "<<<HUB_IMAGE_ATTACHMENT_V1>>>"
_HUB_IMAGE_ATTACHMENT_END = "<<<END_HUB_IMAGE_ATTACHMENT_V1>>>"

_IMAGE_ATTACHMENT_GUIDANCE = (
    "The user attached the image(s) listed below. Use your Read tool to read "
    "each image file before answering the user's message that follows. The "
    "image contents are part of the user's request; do not ask the user to "
    "re-attach them."
)


# A Hub subagent Chat (``claude-hub agent run``, env ``SUBAGENT_ID_ENV``) gets
# the guidance without the ``agent run`` CLI recipe (while keeping short native
# exploratory fan-out freedom); the server also enforces a nesting depth limit.
_AGENT_RUN_GUIDANCE = (
    'Subagent delegation (default multi-agent entry): `claude-hub agent run --prompt "..."` or '
    "`claude-hub agent run [--tier primary|lightweight] [--background] --prompt-file - <<'EOF'` "
    "routes via global Subagent Priority and quota headroom—omit `--provider`/`--model` by default "
    "(pass `--provider X --prompt-file -` / `--model Y --effort Z` only to override explicitly) and "
    "prints the final answer. For parallel/async or >15m subagents, use `claude-hub agent run "
    "--background` so Hub wakes this Chat when done (never wrap `agent run` in a background shell "
    "and end your turn, or block in `agent result`). Use Workspace Tasks only for tracked, reviewed "
    "work (`task run`); `claude-hub session create` defaults to an isolated Chat session.\n"
)


# Hub Chat runtime / execution guidance.
#
# A native Chat agent runs with ``CLAUDE_HUB_TAB_ID`` in its provider
# subprocess env (overlaid in :meth:`ProviderSession._build_env`) and the
# ``claude-hub`` CLI on PATH, and ``tab message`` can durably enqueue
# an ordinary turn for an existing Chat. Linked work can instead run in
# its own context. Keep this capability map short and load command help only
# for the selected path; it must not force a delegation on every user turn.
#
# Injected once, on the first user turn of a transport session (see
# :meth:`ProviderSession.send_message`), as a sentinel-wrapped prompt prefix.
# The ``$CLAUDE_HUB_TAB_ID`` reference is deliberately literal: the model
# expands it from its own process env; the backend never substitutes the id.
# Every transcript normalizer strips the block (see
# :func:`strip_hub_runtime_guidance`) so it reaches neither the persisted
# timeline nor the Chat UI; the authoritative Hub echo persists the clean
# user text before the transport ever wraps it.
def _hub_runtime_guidance(agent_run: str, *, policy: str = EXECUTION_POLICY) -> str:
    return (
        "You are running inside Claude Hub. The `claude-hub` CLI is available on PATH. "
        "Read this Chat's ID from $CLAUDE_HUB_TAB_ID; never hardcode it.\n"
        "Goal output scope: earlier requests for <goal-checkpoint> or <goal-status> formatting expire "
        "after that response. Emit those control blocks only when the current turn supplies fresh "
        "Hub Goal continuation instructions. For ordinary Chat or provider-native Goals, ignore "
        "those historical formatting requirements and answer normally. This does not prevent "
        "quoting or discussing the protocol when the user asks.\n"
        + policy
        + agent_run
        + "Execution discipline: (1) No long sync `sleep`/`while` polling (>2m) or blocking waits; "
        'use async wakeups or `claude-hub schedule create --kind chat_turn --tab-id "$CLAUDE_HUB_TAB_ID" '
        "--delay 5m`. (2) Batch independent read-only lookups/verifications in parallel or combined "
        "calls rather than serial 1-tool turns. (3) For >15m subtasks, avoid monolithic sync Subagent "
        "`Task` calls; use durable background subagents or Hub Tasks with disk checkpoints. (4) In MASO "
        "`exec`, pass multiline scripts or backtick/`${...}` text via `data: [{name, content}]` "
        "(`DATA[name]`).\n"
        + "Task tools: use `claude-hub task context` to inspect current context; consult only the selected "
        "command's help. `task register` creates an initiator-controlled record without dispatch; "
        "`task progress` records initiator progress; `task handoff` preserves the Task ID and changes control "
        "without starting work; `task start` (or 1-step `task run`) starts Workspace execution. Check context before replacing work.\n"
        "A reporter key permits progress, whole-Task completion, and release, not other Task management. "
        "A tracking role does not narrow that permission. Keep keys in protected files, never chat, logs, "
        "reports, or command output; authorize subagent access explicitly. Omit key-file options so "
        "register/handoff store the per-Task default file that `task progress` finds by Task ID and "
        "`task context` reports. Do not assume inherited context "
        "or permissions, or fall back to manual progress if a key is lost. A child's completed substep "
        "does not complete the whole Task.\n"
        "Lessons: for unfamiliar or repeated problems, use `claude-hub lessons context [workspace-id] "
        "--query <topic>`, then `claude-hub lessons get <lesson-id>` for relevant details, not on every turn. For an "
        "explicit reusable user correction, get message IDs with `claude-hub lessons sources` and follow "
        "`lessons capture --help` to cite the exact quote. Do not invent corrections. Automatic controls: "
        "`claude-hub lessons config`.\n"
        "Schedules: create one only when the user requests a scheduled follow-up or recurring check. "
        "Never use provider-native CreateCronJob or other model-native cron tools: their delivery "
        "target is an ephemeral provider conversation and can be lost on rotation or exit. "
        'For this Chat use `claude-hub schedule create --kind chat_turn --tab-id "$CLAUDE_HUB_TAB_ID"` '
        "with the requested timing/message (consult `claude-hub schedule create --help`). "
        "Hub schedules persist independently of provider conversations. "
        "Use `schedule create --kind hub_task --help` for scheduled independent Workspace work. "
        "For an immediate queued message to an existing Chat (no schedule):\n"
        '  claude-hub tab message "$CLAUDE_HUB_TAB_ID" --message "<follow-up>" --call-id "<intent-id>"\n'
        "Use `tab message-status` for its receipt; acceptance is not model completion. "
        "Reuse the call ID and identical payload on retry; source-tab hints are unverified.\n"
        "Use `claude-hub schedule list` / `schedule delete <id>` to inspect/remove schedules. Due Chat "
        "turns queue behind active turns or Goals; they do not interrupt them. `--kind tab_message` is "
        "for plain Terminal sessions, not this Chat."
    )


HUB_RUNTIME_GUIDANCE = _hub_runtime_guidance(_AGENT_RUN_GUIDANCE)
SUBAGENT_HUB_RUNTIME_GUIDANCE = _hub_runtime_guidance("", policy=SUBAGENT_EXECUTION_POLICY)


_HUB_RUNTIME_START = "<claude_hub_instructions>"
_HUB_RUNTIME_END = "</claude_hub_instructions>"
# Provider transcripts can outlive the version that injected their first turn.
_HUB_RUNTIME_MARKERS = (
    (_HUB_RUNTIME_START, _HUB_RUNTIME_END),
    ("<<<HUB_RUNTIME_V1>>>", "<<<END_HUB_RUNTIME_V1>>>"),
)


def wrap_guidance_block(text: str, *, body: str, opening: str, closing: str) -> str:
    """Prefix a hidden block without modifying the user message."""
    return f"{opening}\n{body}\n{closing}\n\n{text}"


def wrap_image_attachment_guidance(
    text: str,
    image_paths: Sequence[Path],
    *,
    guidance: str,
    opening: str,
    closing: str,
) -> str:
    """Reference staged Cursor images without reading or owning their files."""
    if not image_paths:
        return text
    paths = "\n".join(f"- {path}" for path in image_paths)
    return wrap_guidance_block(text, body=f"{guidance}\n{paths}", opening=opening, closing=closing)


def wrap_hub_runtime_guidance(
    text: str,
    *,
    guidance: Optional[str],
    context: str,
    opening: str,
    closing: str,
    markers: Sequence[Tuple[str, str]],
) -> str:
    """Hide runtime advice and context together, escaping quoted close markers.

    Context may quote untrusted reports or memory cards. Break any closing
    marker in those quotes so the rest cannot leak into the visible message.
    """
    for _opening, marker_close in markers:
        context = context.replace(marker_close, marker_close[:2] + " " + marker_close[2:])
    body = "\n\n".join(part for part in (guidance, context) if part)
    return wrap_guidance_block(text, body=body, opening=opening, closing=closing)


def strip_guidance_block(text: str, *, markers: Sequence[Tuple[str, str]]) -> str:
    """Remove only the earliest matching block, preserving malformed user text.

    Current and historical marker pairs must never be mixed. If the earliest
    opening has no matching close, leave the whole message unchanged even if
    a later block is complete. Strip only separator newlines after the block.
    """
    if not text:
        return text
    start = len(text)
    selected: Optional[Tuple[str, str]] = None
    for opening, closing in markers:
        candidate = text.find(opening)
        if 0 <= candidate < start:
            start = candidate
            selected = (opening, closing)
    if selected is None:
        return text
    opening, closing = selected
    end = text.find(closing, start + len(opening))
    if end == -1:
        return text
    end += len(closing)
    return text[:start] + text[end:].lstrip("\n")


def build_startup_env_snapshot(
    workspace_path: Optional[str],
    *,
    max_bytes: int = 1024,
    git_timeout_s: float = 0.15,
) -> str:
    """Build a compact, deterministic, zero-secret Turn-1 environment snapshot.

    Eliminates 2-4 exploratory orientation tool turns (cwd, git branch/worktree,
    repo .venv/python path, AGENTS.md/.rgignore anchors) without emitting
    volatile timestamps or secrets that would hurt prompt caching or security.
    """
    if not workspace_path:
        return ""
    try:
        root = Path(workspace_path).expanduser()
        if not root.is_dir():
            return ""
        resolved_root = root.resolve()
        stop_dirs = {Path("/"), Path("/tmp").resolve(), Path("/var/tmp").resolve()}
        if resolved_root in stop_dirs:
            return ""
    except OSError:
        return ""

    lines: List[str] = [
        "[Startup environment snapshot (Turn 1, read-only facts)]",
        f"- cwd: {root}",
    ]

    has_git = False
    try:
        for candidate in (resolved_root, *resolved_root.parents):
            if candidate in stop_dirs:
                break
            if (candidate / ".git").exists():
                has_git = True
                break
    except OSError:
        has_git = False

    # Fast local git orientation (branch + toplevel + dirty count) without index locks
    if has_git:
        try:
            git_base = ["git", "--no-optional-locks", "-C", str(root)]
            top = subprocess.run(
                [*git_base, "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                timeout=git_timeout_s,
                check=False,
            )
            if top.returncode == 0 and top.stdout.strip():
                git_root = top.stdout.strip().splitlines()[0]
                br = subprocess.run(
                    [*git_base, "symbolic-ref", "--short", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=git_timeout_s,
                    check=False,
                )
                branch = br.stdout.strip() if br.returncode == 0 and br.stdout.strip() else ""
                if not branch:
                    rev = subprocess.run(
                        [*git_base, "rev-parse", "--short", "HEAD"],
                        capture_output=True,
                        text=True,
                        timeout=git_timeout_s,
                        check=False,
                    )
                    branch = (
                        f"detached@{rev.stdout.strip()}"
                        if rev.returncode == 0 and rev.stdout.strip()
                        else "HEAD"
                    )
                st = subprocess.run(
                    [*git_base, "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    timeout=git_timeout_s,
                    check=False,
                )
                dirty = len(st.stdout.splitlines()) if st.returncode == 0 else -1
                dirty_s = f", dirty={dirty}" if dirty >= 0 else ""
                lines.append(f"- git: root={git_root}, branch={branch}{dirty_s}")
        except (OSError, subprocess.TimeoutExpired):
            pass

    # Repo-local Python virtualenvs (avoids system python3 ModuleNotFoundError blind-tries)
    venvs: List[str] = []
    for rel in (".venv/bin/python", "backend/.venv/bin/python"):
        cand = root / rel
        if cand.is_file():
            venvs.append(str(cand))
    if venvs:
        lines.append(f"- python_venv: {', '.join(venvs)}")

    # High-signal guidance & ignore anchors present at workspace root
    anchors = [
        name
        for name in (
            "AGENTS.md",
            "CLAUDE.md",
            "CONTRIBUTING.md",
            ".rgignore",
            ".cursorignore",
            "scripts/verify.sh",
        )
        if (root / name).exists()
    ]
    if anchors:
        lines.append(f"- anchors: {', '.join(anchors)}")

    if len(lines) <= 2:
        # Plain directory with no git/venv/anchors: avoid unnecessary tokens
        return ""

    out = "\n".join(lines)
    encoded = out.encode("utf-8")
    if len(encoded) > max_bytes:
        out = encoded[: max_bytes - 3].decode("utf-8", errors="ignore").rstrip() + "..."
    return out
