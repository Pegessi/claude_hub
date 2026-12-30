"""``agent run`` and companions: unified cross-provider subagent execution.

Plain ``agent run`` stays lightweight without creating a WorkspaceTask. When
code/branch delivery, an isolated worktree, blind review, or human approval is
required, attach ``--create-task --worktree [--task-mode reviewed]`` or bind an
existing ``--task-id``.
"""

from __future__ import annotations

import os
import re
import sys
import time
import uuid
from typing import Any, Callable, Dict, Optional

import click

from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubClient, HubError
from claude_hub.cli.commands.common import resolve_cli_local_path
from claude_hub.cli.output import emit, print_rows
from claude_hub.models.subagent import SUBAGENT_ID_ENV

PROVIDERS = ["claude", "codex", "traex", "cursor", "maso", "antigravity"]


@click.group()
def agent() -> None:
    """Run cross-provider subagents (optionally linked to a delivery WorkspaceTask)."""


EXIT_FAILED = 1
EXIT_TIMEOUT = 124
EXIT_CANCELLED = 130
_POLL_SECONDS = 20.0
_TRANSPORT_RETRY_SECONDS = 90.0
_PROGRESS_EVERY_SECONDS = 60.0
_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
SUBAGENT_COLUMNS = [
    "id",
    "agent_type",
    "name",
    "keep",
    "closed",
    "last_status",
    "turn_count",
    "tab_id",
]

RUN_HELP = """Delegate work to a Hub subagent and print its final answer.

\b
Default delegation (follows global Subagent Priority & quota headroom):
  claude-hub agent run [--tier primary|lightweight] [--background] --prompt-file - <<'EOF'
  ...task...
  EOF
uses the shared Subagent Priority tier configured in Settings (`primary` by default,
or `--tier lightweight` for read-only/triage helpers; pass `--provider X --model Y --effort Z`
only to override explicitly) and returns the subagent's final answer on stdout
(progress goes to stderr). Plain read-only/triage calls create no WorkspaceTask.

\b
Delivery tasks (isolated worktree, blind review & Pending Approvals):
  claude-hub agent run --background --create-task --worktree [--task-mode reviewed] \\
    [--task-title "..."] --prompt-file - <<'EOF'
  ...implementation contract...
  EOF
  claude-hub agent run --background --task-id <TASK_ID> [--worktree] --prompt-file -
When linked to an active Task (`--create-task` or `--task-id`), the subagent
survives parent Chat archive/deletion, runs blind review (in `reviewed` mode)
before waking the parent Chat with Task/branch/review status, and closes
automatically when the Task is accepted or aborted.

\b
The subagent is a native Hub Chat (visible in the UI) linked to the calling
Chat ($CLAUDE_HUB_TAB_ID); for plain (non-task) subagents, archiving or deleting
that Chat closes it. By default it runs in the current directory, blocks until
done and is archived a few seconds afterwards. --keep leaves it open for `agent send`.

A turn starts with a 45m budget (--timeout) and renews itself in bounded steps
while it keeps producing tool calls or model output, so pass a larger --timeout
only when a single step already needs longer. Two minutes before the final
deadline the model is asked once to stop starting work and summarize. If the
turn still times out, the result carries a bounded summary of the tools it ran,
its last output and the working directory's git state, and the Chat stays
resumable for 30 minutes: `agent send ID --prompt ...` finishes the job in
place instead of starting over.
--background prints ids immediately and automatically wakes the parent Chat when done.
--no-notify-parent disables auto-wakeup; collect with `agent result ID --wait`.

\b
Approvals: the subagent inherits the calling Chat's solo mode; without a
parent it runs solo (no approvals). --solo/--no-solo overrides. Nobody can
approve from here: a turn that stops for an approval or question fails with
instructions (re-run with --solo, or --keep and answer in Web Chat).

\b
Ctrl-C in `run`/`send` cancels the turn that command started (also while it
is still being created); in `agent result --wait` it only stops watching.
Subagents nest at most 2 levels deep, counted from the calling Chat; a
subagent's own subagents are always linked to it (--no-parent is refused).
Exit codes: 0 completed, 1 failed, 124 timeout, 130 cancelled/interrupted.
Retries reuse --call-id so one call never starts twice.
"""


def _parse_duration(value: str) -> float:
    match = _DURATION_RE.match(value)
    if not match:
        raise click.BadParameter("use e.g. 90s, 30m, 2h or plain seconds", param_hint="--timeout")
    seconds = float(match.group(1)) * _UNITS[match.group(2).lower()]
    if seconds <= 0:
        raise click.BadParameter("must be positive", param_hint="--timeout")
    return seconds


def _read_prompt(prompt: Optional[str], prompt_file: Optional[str]) -> str:
    if prompt is not None and prompt_file is not None:
        raise click.UsageError("Pass only one of --prompt and --prompt-file.")
    if prompt is not None:
        text = prompt
    elif prompt_file == "-" or (prompt_file is None and not sys.stdin.isatty()):
        text = sys.stdin.read()
    elif prompt_file is not None:
        try:
            with open(os.path.expanduser(prompt_file), encoding="utf-8") as handle:
                text = handle.read()
        except OSError as exc:
            raise click.ClickException(f"cannot read --prompt-file: {exc}") from exc
    else:
        raise click.UsageError("Provide the task with --prompt, --prompt-file FILE, or stdin.")
    if not text.strip():
        raise click.UsageError("The prompt is empty.")
    return text


def _note(message: str) -> None:
    click.echo(f"[agent] {message}", err=True)


def _post_with_retry(call: Any) -> Any:
    """Retry transport failures only; the call_id makes the POST idempotent."""
    deadline = time.monotonic() + _TRANSPORT_RETRY_SECONDS
    delay = 1.0
    while True:
        try:
            return call()
        except HubError as exc:
            if exc.status is not None or time.monotonic() >= deadline:
                raise
            _note(f"Hub unreachable ({exc}); retrying")
            time.sleep(delay)
            delay = min(delay * 2, 10.0)


def _wait_for_turn(
    client: HubClient,
    subagent_id: str,
    turn_id: str,
    *,
    timeout_seconds: Optional[float],
) -> Dict[str, Any]:
    """Repeated long-polls, each well within the client HTTP timeout."""
    started = time.monotonic()
    # The server times the turn out itself and reports the effective budget,
    # which grows while the turn renews. This local bound only guards a Hub
    # that never answers.
    hard_deadline = None if timeout_seconds is None else started + timeout_seconds + 120.0
    last_progress = started
    unreachable_since: Optional[float] = None
    result: Dict[str, Any] = {}
    while True:
        try:
            result = client.get_subagent_turn(subagent_id, turn_id, wait=_POLL_SECONDS)
            unreachable_since = None
        except HubError as exc:
            if exc.status is not None:
                raise
            now = time.monotonic()
            unreachable_since = unreachable_since or now
            if now - unreachable_since > _TRANSPORT_RETRY_SECONDS:
                raise
            _note(f"Hub unreachable ({exc}); retrying")
            time.sleep(2.0)
            continue
        if result.get("status") != "running":
            return result
        now = time.monotonic()
        if hard_deadline is not None and now > hard_deadline:
            result = dict(result)
            result["status"] = "timeout"
            result["error"] = "Gave up waiting for the Hub to report a result"
            return result
        reported = result.get("timeout_seconds")
        if isinstance(reported, (int, float)) and not isinstance(reported, bool):
            if hard_deadline is not None:
                hard_deadline = max(hard_deadline, started + float(reported) + 120.0)
        if now - last_progress >= _PROGRESS_EVERY_SECONDS:
            last_progress = now
            budget = ""
            if isinstance(reported, (int, float)) and not isinstance(reported, bool):
                budget = f" / {int(float(reported))}s budget"
                renewals = result.get("renewal_count")
                if isinstance(renewals, int) and renewals > 0:
                    budget += f", renewed {renewals}x"
            _note(f"{subagent_id} still running ({int(now - started)}s{budget})")


def _cancel_quietly(client: HubClient, subagent_id: str, turn_id: str) -> Optional[Dict[str, Any]]:
    try:
        data = client.cancel_subagent(subagent_id, turn_id)
    except HubError as exc:
        _note(f"cancel failed: {exc}")
        return None
    turn = data.get("turn") if isinstance(data, dict) else None
    return turn if isinstance(turn, dict) else None


def _print_started(started: Dict[str, Any], json_output: bool) -> None:
    if json_output:
        emit(started, True)
    else:
        click.echo(f"{started['subagent_id']} {started['turn_id']}")


def _finish(result: Dict[str, Any], json_output: bool) -> None:
    status = result.get("status")
    if json_output:
        emit(result, True)
    elif status == "completed":
        click.echo(result.get("final_text") or "")
    else:
        detail = str(result.get("error") or "no answer").splitlines() or ["no answer"]
        rendered = "\n".join(
            [
                f"[agent] {result.get('subagent_id')} turn {status}: {detail[0]}",
                *(f"[agent]   {line}" for line in detail[1:]),
            ]
        )
        click.echo(rendered, err=True)
        hint = result.get("resume_hint")
        if status == "timeout" and isinstance(hint, str) and hint:
            _note(hint)
    if status == "completed":
        return
    code = {
        "timeout": EXIT_TIMEOUT,
        "cancelled": EXIT_CANCELLED,
        "running": EXIT_TIMEOUT,
    }.get(str(status), EXIT_FAILED)
    click.get_current_context().exit(code)


def _cancel_started(client: HubClient, started: Dict[str, Any], json_output: bool) -> None:
    subagent_id = str(started["subagent_id"])
    turn_id = str(started["turn_id"])
    _note(f"interrupted; cancelling {subagent_id} turn {turn_id}")
    cancelled = _cancel_quietly(client, subagent_id, turn_id)
    result = cancelled or dict(started, status="cancelled", error="Interrupted")
    if result.get("status") == "running":
        result = dict(result, status="cancelled", error="Interrupted")
    _finish(result, json_output)


def _start(
    client: HubClient, post: Callable[[], Any], *, call_id: str, json_output: bool
) -> Dict[str, Any]:
    """POST a create/send; Ctrl-C meanwhile cancels whatever that call started.

    The interrupted POST may already have started a turn. Re-posting the same
    body and call_id returns that turn without starting a second one (or
    starts it now), so it can be cancelled by id.
    """
    try:
        started: Dict[str, Any] = _post_with_retry(post)
        return started
    except KeyboardInterrupt:
        _note(f"interrupted while starting; cancelling call {call_id}")
    try:
        started = post()
    except (KeyboardInterrupt, HubError) as exc:
        reason = str(exc) if isinstance(exc, HubError) else "interrupted again"
        _note(
            f"could not confirm the cancellation ({reason}). If call {call_id} started a "
            "turn, find it with `claude-hub agent list` and stop it with "
            "`claude-hub agent cancel SUBAGENT_ID`."
        )
        click.get_current_context().exit(EXIT_CANCELLED)
    _cancel_started(client, started, json_output)
    # The turn completed before the cancel landed; its answer is printed.
    click.get_current_context().exit(0)


def _block(
    ctx: click.Context,
    client: HubClient,
    started: Dict[str, Any],
    *,
    timeout_seconds: Optional[float],
    json_output: bool,
    cancel_on_interrupt: bool,
) -> None:
    """Wait for the turn. Ctrl-C cancels it only for the command that started it."""
    subagent_id = str(started["subagent_id"])
    turn_id = str(started["turn_id"])
    if started.get("status") != "running":
        _finish(started, json_output)
        return
    try:
        result = _wait_for_turn(client, subagent_id, turn_id, timeout_seconds=timeout_seconds)
    except KeyboardInterrupt:
        if cancel_on_interrupt:
            _cancel_started(client, started, json_output)
            return
        _note(
            f"stopped watching; {subagent_id} turn {turn_id} keeps running. Resume with "
            f"`claude-hub agent result {subagent_id} {turn_id} --wait` or stop it with "
            f"`claude-hub agent cancel {subagent_id}`."
        )
        ctx.exit(EXIT_CANCELLED)
    _finish(result, json_output)


def _resolve_notify_parent(
    notify_parent: Optional[str],
    no_notify_parent: bool,
    background: bool,
) -> Optional[str]:
    if notify_parent is not None and no_notify_parent:
        raise click.UsageError("Pass only one of --notify-parent and --no-notify-parent.")
    notification = "never" if no_notify_parent else notify_parent
    if notification is None and background:
        return "always"
    return notification


def _common_turn_options(func: Any) -> Any:
    func = click.option(
        "--notify-parent",
        type=click.Choice(["auto", "always", "never"]),
        default=None,
        help="When to wake the parent Chat with the result.",
    )(func)
    func = click.option(
        "--no-notify-parent",
        is_flag=True,
        help="Disable automatic parent Chat wakeup.",
    )(func)
    func = click.option(
        "--json",
        "json_flag",
        is_flag=True,
        default=False,
        help="Print the structured result.",
    )(func)
    func = click.option(
        "--background",
        is_flag=True,
        default=False,
        help="Return ids immediately; collect with `agent result ID --wait`.",
    )(func)
    func = click.option(
        "--call-id",
        default=None,
        help="Idempotency key (default: a fresh id per invocation; reuse it to retry).",
    )(func)
    func = click.option(
        "--timeout",
        "timeout",
        default="45m",
        show_default=True,
        help=(
            "Initial turn budget (e.g. 90s, 45m, 2h). A turn that keeps producing tool "
            "or model output renews itself in bounded steps; omit unless one step "
            "already needs longer."
        ),
    )(func)
    func = click.option(
        "--prompt-file", default=None, help="Read the prompt from FILE ('-' for stdin)."
    )(func)
    func = click.option("--prompt", default=None, help="Prompt text.")(func)
    return func


@agent.command("run", help=RUN_HELP)
@click.option(
    "--tier",
    type=click.Choice(["primary", "lightweight"], case_sensitive=False),
    default="primary",
    show_default=True,
    help="Subagent Priority tier from Settings when provider/model is omitted.",
)
@click.option(
    "--provider",
    "--agent-type",
    "provider",
    type=click.Choice(PROVIDERS),
    default=None,
    help="Chat provider override (default: omit to use shared Subagent Priority from Settings).",
)
@click.option("--model", default=None, help="Provider model id.")
@click.option("--effort", default=None, help="Reasoning effort (Codex/TraeX only).")
@click.option(
    "--fast/--no-fast",
    "fast",
    default=None,
    help="Enable or disable Fast mode when supported by the selected model.",
)
@click.option("--cwd", default=None, help="Working directory (default: current directory).")
@click.option(
    "--env-preset",
    default=None,
    help="Built-in or saved env preset by name/id (default: CLI config per provider).",
)
@click.option("--keep", is_flag=True, default=False, help="Keep the Chat for `agent send`.")
@click.option("--name", default=None, help="Chat tab name.")
@click.option(
    "--parent-tab-id",
    envvar="CLAUDE_HUB_TAB_ID",
    default=None,
    help="Calling Chat tab (default $CLAUDE_HUB_TAB_ID); its archive/delete closes the subagent.",
)
@click.option(
    "--no-parent",
    is_flag=True,
    default=False,
    help="Do not link to a parent tab (refused inside a subagent).",
)
@click.option(
    "--solo/--no-solo",
    "solo",
    default=None,
    help="Run without/with approvals (default: inherit the parent Chat's setting, "
    "or solo without a parent).",
)
@click.option(
    "--task-id",
    default=None,
    help="Bind this subagent to an existing WorkspaceTask ID.",
)
@click.option(
    "--create-task",
    is_flag=True,
    default=False,
    help="Create and bind a new delivery WorkspaceTask for this subagent.",
)
@click.option(
    "--task-title",
    default=None,
    help="Title for the created WorkspaceTask (used with --create-task).",
)
@click.option(
    "--task-goal",
    default=None,
    help="Goal statement for the created WorkspaceTask (used with --create-task).",
)
@click.option(
    "--worktree/--no-worktree",
    "task_worktree",
    default=False,
    help="Provision an isolated git worktree for the linked Task and run there.",
)
@click.option(
    "--task-mode",
    type=click.Choice(["direct", "reviewed"], case_sensitive=False),
    default=None,
    help="Delivery mode when --create-task is set (default: reviewed).",
)
@click.option(
    "--auto-accept/--require-acceptance",
    "auto_accept_on_pass",
    default=None,
    help="Override blind-review pass auto-acceptance on a --create-task WorkspaceTask.",
)
@_common_turn_options
@click.pass_context
def agent_run(
    ctx: click.Context,
    tier: str,
    provider: Optional[str],
    model: Optional[str],
    effort: Optional[str],
    fast: Optional[bool],
    cwd: Optional[str],
    env_preset: Optional[str],
    keep: bool,
    name: Optional[str],
    parent_tab_id: Optional[str],
    no_parent: bool,
    solo: Optional[bool],
    task_id: Optional[str],
    create_task: bool,
    task_title: Optional[str],
    task_goal: Optional[str],
    task_worktree: bool,
    task_mode: Optional[str],
    auto_accept_on_pass: Optional[bool],
    prompt: Optional[str],
    prompt_file: Optional[str],
    timeout: str,
    call_id: Optional[str],
    background: bool,
    notify_parent: Optional[str],
    no_notify_parent: bool,
    json_flag: bool,
) -> None:
    if task_id and create_task:
        raise click.UsageError("Pass only one of --task-id and --create-task.")
    if task_worktree and not create_task and not task_id:
        raise click.UsageError("--worktree requires --create-task or --task-id.")
    if auto_accept_on_pass is not None and not create_task:
        raise click.UsageError("--auto-accept/--require-acceptance requires --create-task.")
    notification = _resolve_notify_parent(notify_parent, no_notify_parent, background)
    timeout_seconds = _parse_duration(timeout)
    text = _read_prompt(prompt, prompt_file)
    settings = ctx.obj
    preset = (
        env_preset
        or (settings.env_preset_for_agent_type(provider) if provider else None)
        or getattr(settings, "default_env_preset", None)
    )
    body: Dict[str, Any] = {
        "prompt": text,
        "cwd": resolve_cli_local_path(cwd or "."),
        "keep": keep,
        "call_id": call_id or f"agent-run-{uuid.uuid4().hex}",
        "timeout_seconds": timeout_seconds,
    }
    if notification is not None:
        body["notify_parent"] = notification
    normalized_tier = (tier or "primary").strip().lower()
    tier_source = ctx.get_parameter_source("tier")
    if normalized_tier != "primary" or tier_source == click.core.ParameterSource.COMMANDLINE:
        body["tier"] = normalized_tier
    if provider:
        body["agent_type"] = provider
    if fast is not None:
        body["fast"] = fast
    if solo is not None:
        body["solo_mode"] = solo
    if create_task:
        body["create_task"] = True
    if task_worktree:
        body["task_worktree"] = True
    if task_mode:
        body["task_mode"] = task_mode.lower()
    if auto_accept_on_pass is not None:
        body["auto_accept_on_pass"] = auto_accept_on_pass
    # Caller identity always goes along, independent of --parent-tab-id and
    # --no-parent: the server counts nesting depth from the caller and links a
    # subagent caller's subagents to its own Chat.
    for key, value in (
        ("model", model),
        ("effort", effort),
        ("env_preset", preset),
        ("name", name),
        ("task_id", task_id),
        ("task_title", task_title),
        ("task_goal", task_goal),
        ("parent_tab_id", None if no_parent else (parent_tab_id or None)),
        ("caller_tab_id", os.environ.get("CLAUDE_HUB_TAB_ID", "").strip()),
        ("caller_subagent_id", os.environ.get(SUBAGENT_ID_ENV, "").strip()),
    ):
        if value:
            body[key] = value
    json_output = json_flag or cli_main.as_json(ctx)
    try:
        with cli_main.get_client(ctx) as client:
            started = _start(
                client,
                lambda: client.create_subagent(body),
                call_id=body["call_id"],
                json_output=json_output,
            )
            effective_provider = provider or started.get("agent_type") or "default"
            task_suffix = ""
            if started.get("task_id"):
                task_suffix = f"; task {started['task_id']}"
                if started.get("worktree_branch"):
                    task_suffix += f" ({started['worktree_branch']})"
            _note(
                f"subagent {started['subagent_id']} ({effective_provider}) started in tab "
                f"{started.get('tab_id')}; turn {started['turn_id']}{task_suffix}"
            )
            if background:
                _print_started(started, json_output)
                return
            _block(
                ctx,
                client,
                started,
                timeout_seconds=timeout_seconds,
                json_output=json_output,
                cancel_on_interrupt=True,
            )
    except HubError as exc:
        raise click.ClickException(str(exc)) from exc


@agent.command("send")
@click.argument("subagent_id")
@_common_turn_options
@click.pass_context
def agent_send(
    ctx: click.Context,
    subagent_id: str,
    prompt: Optional[str],
    prompt_file: Optional[str],
    timeout: str,
    call_id: Optional[str],
    background: bool,
    notify_parent: Optional[str],
    no_notify_parent: bool,
    json_flag: bool,
) -> None:
    """Send a follow-up turn to a subagent created with `agent run --keep`."""
    notification = _resolve_notify_parent(notify_parent, no_notify_parent, background)
    timeout_seconds = _parse_duration(timeout)
    body: Dict[str, Any] = {
        "prompt": _read_prompt(prompt, prompt_file),
        "call_id": call_id or f"agent-send-{uuid.uuid4().hex}",
        "timeout_seconds": timeout_seconds,
    }
    if notification is not None:
        body["notify_parent"] = notification
    json_output = json_flag or cli_main.as_json(ctx)
    try:
        with cli_main.get_client(ctx) as client:
            started = _start(
                client,
                lambda: client.send_subagent_turn(subagent_id, body),
                call_id=str(body["call_id"]),
                json_output=json_output,
            )
            if background:
                _print_started(started, json_output)
                return
            _block(
                ctx,
                client,
                started,
                timeout_seconds=timeout_seconds,
                json_output=json_output,
                cancel_on_interrupt=True,
            )
    except HubError as exc:
        raise click.ClickException(str(exc)) from exc


@agent.command("result")
@click.argument("subagent_id")
@click.argument("turn_id", required=False)
@click.option("--wait", is_flag=True, default=False, help="Block until the turn finishes.")
@click.option(
    "--json",
    "json_flag",
    is_flag=True,
    default=False,
    help="Print the structured result.",
)
@click.pass_context
def agent_result(
    ctx: click.Context,
    subagent_id: str,
    turn_id: Optional[str],
    wait: bool,
    json_flag: bool,
) -> None:
    """Show a subagent turn result (default: its latest turn).

    Prints the final answer when completed. Exit codes as for `agent run`;
    a still-running turn without --wait exits 124 after printing its status.
    Ctrl-C during --wait only stops watching (exit 130); the turn keeps running.
    """
    json_output = json_flag or cli_main.as_json(ctx)
    try:
        with cli_main.get_client(ctx) as client:
            result = client.get_subagent_turn(subagent_id, turn_id)
            if wait and result.get("status") == "running":
                _block(
                    ctx,
                    client,
                    result,
                    timeout_seconds=None,
                    json_output=json_output,
                    cancel_on_interrupt=False,
                )
                return
    except HubError as exc:
        raise click.ClickException(str(exc)) from exc
    _finish(result, json_output)


@agent.command("list")
@click.option(
    "--parent-tab-id",
    envvar="CLAUDE_HUB_TAB_ID",
    default=None,
    help="Only subagents of this tab (default $CLAUDE_HUB_TAB_ID).",
)
@click.option("--all", "all_parents", is_flag=True, default=False, help="Any parent.")
@click.option("--include-closed", is_flag=True, default=False, help="Include closed subagents.")
@click.pass_context
def agent_list(
    ctx: click.Context,
    parent_tab_id: Optional[str],
    all_parents: bool,
    include_closed: bool,
) -> None:
    """List subagents started by `agent run`."""
    params: Dict[str, Any] = {"include_closed": include_closed}
    if parent_tab_id and not all_parents:
        params["parent_tab_id"] = parent_tab_id
    try:
        with cli_main.get_client(ctx) as client:
            rows = client.list_subagents(params)
    except HubError as exc:
        raise click.ClickException(str(exc)) from exc
    if cli_main.as_json(ctx):
        emit(rows, True)
    else:
        print_rows(rows, SUBAGENT_COLUMNS)


@agent.command("cancel")
@click.argument("subagent_id")
@click.pass_context
def agent_cancel(ctx: click.Context, subagent_id: str) -> None:
    """Cancel a subagent's running turn."""
    try:
        with cli_main.get_client(ctx) as client:
            data = client.cancel_subagent(subagent_id)
    except HubError as exc:
        raise click.ClickException(str(exc)) from exc
    emit(data, cli_main.as_json(ctx))


@agent.command("close")
@click.argument("subagent_id")
@click.pass_context
def agent_close(ctx: click.Context, subagent_id: str) -> None:
    """Cancel any running turn and archive the subagent's Chat (history kept)."""
    try:
        with cli_main.get_client(ctx) as client:
            data = client.close_subagent(subagent_id)
    except HubError as exc:
        raise click.ClickException(str(exc)) from exc
    emit(data, cli_main.as_json(ctx))


@agent.command("steer")
@click.argument("subagent_id")
@click.option(
    "--message",
    "-m",
    required=True,
    help="Corrective guidance to inject into the running subagent turn.",
)
@click.option(
    "--restart-with-salvage",
    is_flag=True,
    default=False,
    help=(
        "If the provider does not support in-flight steering, cancel gracefully, "
        "collect salvage, and start a warm follow-up turn carrying the message."
    ),
)
@click.option(
    "--json",
    "json_flag",
    is_flag=True,
    default=False,
    help="Print the structured result.",
)
@click.pass_context
def agent_steer(
    ctx: click.Context,
    subagent_id: str,
    message: str,
    restart_with_salvage: bool,
    json_flag: bool,
) -> None:
    """Steer a running subagent in place without stopping its turn."""
    if not message.strip():
        raise click.UsageError("--message must not be blank.")
    payload: Dict[str, Any] = {
        "message": message,
        "restart_with_salvage": bool(restart_with_salvage),
    }
    json_output = json_flag or cli_main.as_json(ctx)
    try:
        with cli_main.get_client(ctx) as client:
            data = client._request(
                "POST",
                f"/api/subagents/{subagent_id}/steer",
                json=payload,
            )
    except HubError as exc:
        raise click.ClickException(str(exc)) from exc
    if json_output:
        emit(data, True)
    else:
        delivery = data.get("delivery") if isinstance(data, dict) else "unknown"
        detail = data.get("detail") if isinstance(data, dict) else ""
        click.echo(f"{subagent_id} steered ({delivery}): {detail}")


@agent.command("extend")
@click.argument("subagent_id")
@click.option(
    "--minutes",
    type=click.FloatRange(1.0, 60.0),
    required=True,
    help="Extra budget in minutes (1..60) to grant the running subagent turn.",
)
@click.option(
    "--reason",
    default=None,
    help="Optional reason explaining why the subagent is authorized for more time.",
)
@click.option(
    "--json",
    "json_flag",
    is_flag=True,
    default=False,
    help="Print the structured result.",
)
@click.pass_context
def agent_extend(
    ctx: click.Context,
    subagent_id: str,
    minutes: float,
    reason: Optional[str],
    json_flag: bool,
) -> None:
    """Extend a running subagent's time budget and re-enable automatic renewal."""
    payload: Dict[str, Any] = {"minutes": float(minutes)}
    if reason is not None:
        if not reason.strip():
            raise click.UsageError("--reason must not be blank.")
        payload["reason"] = reason.strip()
    json_output = json_flag or cli_main.as_json(ctx)
    try:
        with cli_main.get_client(ctx) as client:
            data = client._request(
                "POST",
                f"/api/subagents/{subagent_id}/extend",
                json=payload,
            )
    except HubError as exc:
        raise click.ClickException(str(exc)) from exc
    if json_output:
        emit(data, True)
    else:
        effective = data.get("effective_timeout_seconds") if isinstance(data, dict) else None
        effective_str = f" (effective budget: {int(float(effective))}s)" if effective else ""
        click.echo(f"{subagent_id} extended by {minutes:g}m{effective_str}")
