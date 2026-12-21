"""``schedule`` command group — manage scheduled tasks.

Four kinds are supported:
* ``chat_turn`` — queue a native turn in an existing Chat conversation.
* ``tab_message`` — type a message into an existing terminal tab's pane.
* ``new_session`` — create a new session in a workspace and send it a message.
* ``hub_task`` — publish a Hub-native task that runs in an isolated session.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import click

from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubError
from claude_hub.cli.commands.common import (
    merge_payload,
    parse_json_object,
    resolve_workspace_id,
)
from claude_hub.cli.output import emit, print_rows, truncate

SCHEDULE_COLUMNS = [
    "id",
    "name",
    "kind",
    "enabled",
    "next_run_at",
    "last_run_at",
    "last_status",
    "run_count",
]

SCHEDULE_KINDS = ["chat_turn", "tab_message", "new_session", "hub_task"]
PROBE_TRIGGER_CHOICES = ["zero", "nonzero", "stdout_nonempty", "stdout_changed"]
RUN_COLUMNS = ["scheduled_for", "status", "id", "error"]
_SLUG_RE = re.compile(r"[^a-zA-Z0-9]+")

_DELAY_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(d|days?|h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)",
    re.IGNORECASE,
)
_UNIT_SECONDS: Dict[str, float] = {
    "s": 1.0,
    "sec": 1.0,
    "secs": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "m": 60.0,
    "min": 60.0,
    "mins": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hrs": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
    "d": 86400.0,
    "day": 86400.0,
    "days": 86400.0,
}


def parse_delay_duration(raw: str) -> timedelta:
    """Parse a positive relative delay string (e.g. '30s', '5m', '2h', '4h', '1h30m')."""
    text = (raw or "").strip()
    if not text:
        raise click.ClickException(
            "Invalid --delay duration ''; use positive s/m/h/d values such as 30s, 5m, 2h, or 4h."
        )
    pos = 0
    total_seconds = 0.0
    matched_any = False
    for match in _DELAY_TOKEN_RE.finditer(text):
        if text[pos : match.start()].strip():
            matched_any = False
            break
        amount = float(match.group(1))
        unit = match.group(2).lower()
        total_seconds += amount * _UNIT_SECONDS[unit]
        pos = match.end()
        matched_any = True
    if not matched_any or text[pos:].strip() or total_seconds <= 0.0:
        raise click.ClickException(
            f"Invalid --delay duration {raw!r}; use positive s/m/h/d values such as 30s, 5m, 2h, or 4h."
        )
    return timedelta(seconds=total_seconds)


def resolve_delay_run_at(delay: str, *, now: Optional[datetime] = None) -> str:
    """Convert a relative delay string into a local naive ISO 8601 one-shot run_at timestamp."""
    delta = parse_delay_duration(delay)
    base = now if now is not None else datetime.now().astimezone().replace(tzinfo=None)
    if base.tzinfo is not None and base.tzinfo.utcoffset(base) is not None:
        base = base.astimezone().replace(tzinfo=None)
    target = (base + delta).replace(microsecond=0)
    return target.isoformat()


def parse_duration_seconds(raw: str, *, option_name: str = "--interval") -> int:
    """Parse an integer number of seconds or a duration string (e.g. '30s', '5m', '2h')."""
    text = (raw or "").strip()
    if not text:
        raise click.UsageError(
            f"Invalid {option_name} value ''; use positive seconds or s/m/h/d values such as 30s, 5m, or 2h."
        )
    if text.isdigit():
        seconds = int(text)
        if seconds < 1:
            raise click.UsageError(f"{option_name} must be at least 1 second.")
        return seconds
    try:
        delta = parse_delay_duration(text)
    except click.ClickException as exc:
        raise click.UsageError(exc.message.replace("--delay", option_name)) from None
    seconds = int(round(delta.total_seconds()))
    if seconds < 1:
        raise click.UsageError(f"{option_name} must be at least 1 second.")
    return seconds


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _build_recurring_probe_gate_error(body: Dict[str, Any]) -> str:
    """Build an actionable exit-2 stderr teaching message for recurring chat_turn schedules."""
    name = body.get("name") or "my-watch"
    message = body.get("message") or "Handle the alert shown in [Probe Triggered]."
    if body.get("cron"):
        timing_flag = f"--cron {body['cron']!r}"
    else:
        interval = body.get("interval_seconds") or 300
        timing_flag = f"--interval {interval}"
    return (
        "Recurring `chat_turn` schedules require `--probe-cmd` (zero-token pre-check) "
        "or an explicit `--no-probe-reason`.\n"
        "Why: waking an LLM on every tick just to run a check wastes tokens on no-op turns.\n"
        "Recommended (0 LLM tokens when nothing changed — copy and adjust):\n"
        f"  claude-hub schedule watch --name {name!r} {timing_flag} \\\n"
        "    --probe-cmd '<shell check: exit 0 when normal, non-zero to wake LLM>' \\\n"
        f"    --message {message!r}\n"
        "If this recurring task genuinely requires an LLM every tick with no deterministic "
        "pre-check, re-run with:\n"
        '  --no-probe-reason "<why no deterministic pre-probe can filter no-op runs>"'
    )


def _enforce_recurring_chat_turn_probe_gate(body: Dict[str, Any]) -> None:
    """Reject recurring ``chat_turn`` schedules lacking both probe_cmd and no_probe_reason."""
    if body.get("kind") != "chat_turn":
        return
    is_recurring = body.get("interval_seconds") is not None or _non_empty_str(body.get("cron"))
    if not is_recurring:
        return
    if _non_empty_str(body.get("probe_cmd")) or _non_empty_str(body.get("no_probe_reason")):
        return
    raise click.UsageError(_build_recurring_probe_gate_error(body))


def _default_watch_name(probe_cmd: str) -> str:
    slug = _SLUG_RE.sub("-", probe_cmd.strip()).strip("-").lower() or "probe"
    return f"watch-{slug[:36]}"


def _schedule_body(
    payload_json: Optional[str],
    *,
    name: Optional[str],
    kind: Optional[str],
    enabled: Optional[bool],
    run_at: Optional[str],
    cron: Optional[str],
    interval: Optional[int],
    tab_id: Optional[str],
    workspace_id: Optional[str],
    agent_type: Optional[str],
    message: Optional[str],
    task_title: Optional[str],
    env_preset: Optional[str] = None,
    delay: Optional[str] = None,
    now: Optional[datetime] = None,
    probe_cmd: Optional[str] = None,
    probe_cwd: Optional[str] = None,
    probe_timeout_seconds: Optional[int] = None,
    probe_trigger_on: Optional[str] = None,
    no_probe_reason: Optional[str] = None,
    auto_delete_after_trigger: Optional[bool] = None,
    expires_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a scheduled-task body, validating the schedule spec locally."""
    schedule_fields = [run_at, delay, cron, interval]
    provided = [f for f in schedule_fields if f is not None]
    if len(provided) > 1:
        raise click.ClickException(
            "Only one of --run-at, --delay, --cron, or --interval may be set."
        )
    effective_run_at = resolve_delay_run_at(delay, now=now) if delay is not None else run_at
    return merge_payload(
        payload_json,
        name=name,
        kind=kind,
        enabled=enabled,
        run_at=effective_run_at,
        cron=cron,
        interval_seconds=interval,
        tab_id=tab_id,
        workspace_id=workspace_id,
        agent_type=agent_type,
        message=message,
        task_title=task_title,
        env_preset=env_preset,
        probe_cmd=probe_cmd,
        probe_cwd=probe_cwd,
        probe_timeout_seconds=probe_timeout_seconds,
        probe_trigger_on=probe_trigger_on,
        no_probe_reason=no_probe_reason,
        auto_delete_after_trigger=auto_delete_after_trigger,
        expires_at=expires_at,
    )


@click.group(cls=cli_main.FuzzyClickGroup)
def schedule() -> None:
    """Manage scheduled tasks (cron / interval / one-off / zero-token watch)."""


@schedule.command("list")
@click.pass_context
def schedule_list(ctx: click.Context) -> None:
    """List all scheduled tasks."""
    try:
        with cli_main.get_client(ctx) as client:
            data = client.list_scheduled_tasks()
    except HubError as e:
        raise click.ClickException(str(e)) from e

    if cli_main.as_json(ctx):
        emit(data, True)
        return

    rows: List[dict] = []
    for item in data or []:
        rows.append(
            {
                "id": item.get("id", ""),
                "name": truncate(item.get("name", "")),
                "kind": item.get("kind", ""),
                "enabled": item.get("enabled", ""),
                "next_run_at": item.get("next_run_at", ""),
                "last_run_at": item.get("last_run_at", ""),
                "last_status": item.get("last_status", ""),
                "run_count": item.get("run_count", ""),
            }
        )
    print_rows(rows, SCHEDULE_COLUMNS)


@schedule.command("get")
@click.argument("schedule_id")
@click.pass_context
def schedule_get(ctx: click.Context, schedule_id: str) -> None:
    """Fetch a single scheduled task."""
    try:
        with cli_main.get_client(ctx) as client:
            data = client.get_scheduled_task(schedule_id)
    except HubError as e:
        raise click.ClickException(str(e)) from e
    emit(data, cli_main.as_json(ctx))


@schedule.command("create")
@click.option(
    "--name",
    default=None,
    help="Human-readable schedule name (auto-filled when --delay is used).",
)
@click.option(
    "--kind",
    required=True,
    type=click.Choice(SCHEDULE_KINDS),
    help="How the schedule fires when due.",
)
@click.option("--run-at", default=None, help="One-shot fire time (ISO 8601).")
@click.option(
    "--delay",
    default=None,
    help="One-shot relative fire delay (e.g. 30s, 5m, 2h, 4h); writes local run_at.",
)
@click.option("--cron", default=None, help="5-field cron expression (e.g. '30 9 * * *').")
@click.option("--interval", type=int, default=None, help="Repeat every N seconds.")
@click.option(
    "--tab-id",
    default=None,
    help="Target Chat/terminal tab (defaults to $CLAUDE_HUB_TAB_ID for chat_turn/tab_message).",
)
@click.option(
    "--workspace-id",
    default=None,
    help="Workspace id (defaults to cwd match for new_session/hub_task).",
)
@click.option(
    "--agent-type",
    default=None,
    help="Agent type for new_session / hub_task (default claude).",
)
@click.option("--message", default=None, help="Message to send / task prompt.")
@click.option("--task-title", default=None, help="Task title (hub_task kind).")
@click.option(
    "--env-preset",
    default=None,
    help="Env preset id/name for the spawned session (new_session / hub_task).",
)
@click.option(
    "--probe-cmd",
    default=None,
    help="Zero-token shell command run before waking the LLM.",
)
@click.option(
    "--probe-cwd",
    default=None,
    help="Working directory for --probe-cmd (defaults to target tab/workspace cwd).",
)
@click.option(
    "--probe-timeout",
    "probe_timeout_seconds",
    type=click.IntRange(1, 55),
    default=None,
    help="Timeout in seconds for --probe-cmd (default 30, range 1-55).",
)
@click.option(
    "--probe-trigger-on",
    type=click.Choice(PROBE_TRIGGER_CHOICES),
    default=None,
    help="When --probe-cmd wakes the action (default: nonzero).",
)
@click.option(
    "--no-probe-reason",
    default=None,
    help="Explicit justification when a recurring chat_turn schedule has no --probe-cmd.",
)
@click.option(
    "--auto-delete-after-trigger/--no-auto-delete-after-trigger",
    default=None,
    help="Auto-delete this schedule once its probe triggers and delivers.",
)
@click.option("--expires-at", default=None, help="Expiration time (ISO 8601) for bounded watches.")
@click.option("--enabled/--disabled", default=True, help="Create enabled (default) or disabled.")
@click.option("--payload-json", default=None, help="Raw JSON object merged into the body.")
@click.pass_context
def schedule_create(
    ctx: click.Context,
    name: Optional[str],
    kind: str,
    run_at: Optional[str],
    delay: Optional[str],
    cron: Optional[str],
    interval: Optional[int],
    tab_id: Optional[str],
    workspace_id: Optional[str],
    agent_type: Optional[str],
    message: Optional[str],
    task_title: Optional[str],
    env_preset: Optional[str],
    probe_cmd: Optional[str],
    probe_cwd: Optional[str],
    probe_timeout_seconds: Optional[int],
    probe_trigger_on: Optional[str],
    no_probe_reason: Optional[str],
    auto_delete_after_trigger: Optional[bool],
    expires_at: Optional[str],
    enabled: bool,
    payload_json: Optional[str],
) -> None:
    """Create a scheduled task. Exactly one of --run-at / --delay / --cron / --interval."""
    raw_payload = parse_json_object(payload_json)
    effective_name = name
    if effective_name is None and "name" not in raw_payload:
        if delay is not None:
            effective_name = f"followup-{delay.strip()}"
        else:
            raise click.UsageError("Missing option '--name'.")
    effective_tab = tab_id
    if (
        effective_tab is None
        and "tab_id" not in raw_payload
        and kind in ("chat_turn", "tab_message")
    ):
        env_tab = os.environ.get("CLAUDE_HUB_TAB_ID", "").strip()
        if env_tab:
            effective_tab = env_tab

    # Enforce recurring chat_turn probe gate locally before hitting the server.
    preview_body = _schedule_body(
        payload_json,
        name=effective_name,
        kind=kind,
        enabled=enabled,
        run_at=run_at,
        delay=delay,
        cron=cron,
        interval=interval,
        tab_id=effective_tab,
        workspace_id=workspace_id,
        agent_type=agent_type,
        message=message,
        task_title=task_title,
        env_preset=env_preset,
        probe_cmd=probe_cmd,
        probe_cwd=probe_cwd,
        probe_timeout_seconds=probe_timeout_seconds,
        probe_trigger_on=probe_trigger_on,
        no_probe_reason=no_probe_reason,
        auto_delete_after_trigger=auto_delete_after_trigger,
        expires_at=expires_at,
    )
    _enforce_recurring_chat_turn_probe_gate(preview_body)

    try:
        with cli_main.get_client(ctx) as client:
            effective_ws = workspace_id
            if (
                effective_ws is None
                and "workspace_id" not in raw_payload
                and kind in ("new_session", "hub_task")
            ):
                effective_ws = resolve_workspace_id(client, None)
            if effective_ws is not None:
                preview_body["workspace_id"] = effective_ws
            data = client._request("POST", "/api/scheduled-tasks", json=preview_body)
    except HubError as e:
        raise click.ClickException(str(e)) from e
    emit(data, cli_main.as_json(ctx))


@schedule.command("watch")
@click.option(
    "--probe-cmd",
    required=True,
    help="Zero-token shell command run every tick before waking the Chat.",
)
@click.option(
    "--message",
    required=True,
    help="Prompt sent to the Chat when --probe-cmd triggers (receives [Probe Triggered] header).",
)
@click.option(
    "--name",
    default=None,
    help="Human-readable schedule name (auto-derived from --probe-cmd if omitted).",
)
@click.option(
    "--interval",
    default=None,
    help="Check interval in seconds or duration string (e.g. 30s, 5m, 15m; default 300s).",
)
@click.option(
    "--cron",
    default=None,
    help="5-field cron expression (mutually exclusive with --interval).",
)
@click.option(
    "--probe-trigger-on",
    type=click.Choice(PROBE_TRIGGER_CHOICES),
    default="nonzero",
    show_default=True,
    help="Condition under which --probe-cmd wakes the Chat.",
)
@click.option(
    "--probe-cwd",
    default=None,
    help="Working directory for --probe-cmd (defaults to target tab cwd).",
)
@click.option(
    "--probe-timeout",
    "probe_timeout_seconds",
    type=click.IntRange(1, 55),
    default=30,
    show_default=True,
    help="Per-probe command timeout in seconds (1-55).",
)
@click.option(
    "--tab-id",
    default=None,
    help="Target Chat tab ID (defaults to $CLAUDE_HUB_TAB_ID).",
)
@click.option(
    "--auto-delete-after-trigger",
    is_flag=True,
    default=False,
    help="Auto-delete this watch after it triggers once.",
)
@click.option("--enabled/--disabled", default=True, help="Create enabled (default) or disabled.")
@click.pass_context
def schedule_watch(
    ctx: click.Context,
    probe_cmd: str,
    message: str,
    name: Optional[str],
    interval: Optional[str],
    cron: Optional[str],
    probe_trigger_on: str,
    probe_cwd: Optional[str],
    probe_timeout_seconds: int,
    tab_id: Optional[str],
    auto_delete_after_trigger: bool,
    enabled: bool,
) -> None:
    """Create a zero-token pre-probe Chat watch schedule (shortest monitoring path)."""
    clean_probe = probe_cmd.strip()
    if not clean_probe:
        raise click.UsageError("--probe-cmd must not be empty.")
    clean_message = message.strip()
    if not clean_message:
        raise click.UsageError("--message must not be empty.")
    if interval is not None and cron is not None:
        raise click.UsageError("Pass either --interval or --cron, not both.")

    effective_tab = (tab_id or "").strip() or os.environ.get("CLAUDE_HUB_TAB_ID", "").strip()
    if not effective_tab:
        raise click.UsageError(
            "Missing --tab-id (and $CLAUDE_HUB_TAB_ID is not set in the environment)."
        )

    body: Dict[str, Any] = {
        "name": (name or "").strip() or _default_watch_name(clean_probe),
        "kind": "chat_turn",
        "enabled": enabled,
        "tab_id": effective_tab,
        "message": clean_message,
        "probe_cmd": clean_probe,
        "probe_timeout_seconds": probe_timeout_seconds,
        "probe_trigger_on": probe_trigger_on,
        "auto_delete_after_trigger": auto_delete_after_trigger,
    }
    if probe_cwd is not None and probe_cwd.strip():
        body["probe_cwd"] = probe_cwd.strip()
    if cron is not None:
        body["cron"] = cron
    else:
        body["interval_seconds"] = parse_duration_seconds(
            interval if interval is not None else "300s",
            option_name="--interval",
        )

    try:
        with cli_main.get_client(ctx) as client:
            data = client._request("POST", "/api/scheduled-tasks", json=body)
    except HubError as e:
        raise click.ClickException(str(e)) from e
    emit(data, cli_main.as_json(ctx))


@schedule.command("update")
@click.argument("schedule_id")
@click.option("--name", default=None, help="New schedule name.")
@click.option("--enabled/--disabled", default=None, help="Enable or disable the schedule.")
@click.option("--run-at", default=None, help="One-shot fire time (ISO 8601).")
@click.option(
    "--delay",
    default=None,
    help="One-shot relative fire delay (e.g. 30s, 5m, 2h, 4h); writes local run_at.",
)
@click.option("--cron", default=None, help="5-field cron expression.")
@click.option("--interval", type=int, default=None, help="Repeat every N seconds.")
@click.option("--tab-id", default=None, help="Target Chat/terminal tab (chat_turn/tab_message).")
@click.option("--workspace-id", default=None, help="Workspace (new_session / hub_task kinds).")
@click.option("--agent-type", default=None, help="Agent type.")
@click.option("--message", default=None, help="Message to send / task prompt.")
@click.option("--task-title", default=None, help="Task title (hub_task kind).")
@click.option(
    "--env-preset",
    default=None,
    help="Env preset id/name for the spawned session (new_session / hub_task).",
)
@click.option("--probe-cmd", default=None, help="Zero-token pre-probe command (empty clears).")
@click.option("--probe-cwd", default=None, help="Working directory for --probe-cmd.")
@click.option(
    "--probe-timeout",
    "probe_timeout_seconds",
    type=click.IntRange(1, 55),
    default=None,
    help="Timeout in seconds for --probe-cmd (1-55).",
)
@click.option(
    "--probe-trigger-on",
    type=click.Choice(PROBE_TRIGGER_CHOICES),
    default=None,
    help="Trigger condition for --probe-cmd.",
)
@click.option(
    "--no-probe-reason",
    default=None,
    help="Explicit reason when a recurring chat_turn schedule has no --probe-cmd.",
)
@click.option(
    "--auto-delete-after-trigger/--no-auto-delete-after-trigger",
    default=None,
    help="Auto-delete this schedule after it triggers once.",
)
@click.option("--expires-at", default=None, help="Expiration time (ISO 8601).")
@click.option("--payload-json", default=None, help="Raw JSON object merged into the body.")
@click.pass_context
def schedule_update(
    ctx: click.Context,
    schedule_id: str,
    name: Optional[str],
    enabled: Optional[bool],
    run_at: Optional[str],
    delay: Optional[str],
    cron: Optional[str],
    interval: Optional[int],
    tab_id: Optional[str],
    workspace_id: Optional[str],
    agent_type: Optional[str],
    message: Optional[str],
    task_title: Optional[str],
    env_preset: Optional[str],
    probe_cmd: Optional[str],
    probe_cwd: Optional[str],
    probe_timeout_seconds: Optional[int],
    probe_trigger_on: Optional[str],
    no_probe_reason: Optional[str],
    auto_delete_after_trigger: Optional[bool],
    expires_at: Optional[str],
    payload_json: Optional[str],
) -> None:
    """Update fields (including --enabled/--disabled) of a scheduled task."""
    body = _schedule_body(
        payload_json,
        name=name,
        kind=None,
        enabled=enabled,
        run_at=run_at,
        delay=delay,
        cron=cron,
        interval=interval,
        tab_id=tab_id,
        workspace_id=workspace_id,
        agent_type=agent_type,
        message=message,
        task_title=task_title,
        env_preset=env_preset,
        probe_cmd=probe_cmd,
        probe_cwd=probe_cwd,
        probe_timeout_seconds=probe_timeout_seconds,
        probe_trigger_on=probe_trigger_on,
        no_probe_reason=no_probe_reason,
        auto_delete_after_trigger=auto_delete_after_trigger,
        expires_at=expires_at,
    )
    touches_recurrence_or_probe = any(
        key in body for key in ("cron", "interval_seconds", "probe_cmd", "no_probe_reason")
    )
    try:
        with cli_main.get_client(ctx) as client:
            if touches_recurrence_or_probe and not (
                _non_empty_str(body.get("probe_cmd")) or _non_empty_str(body.get("no_probe_reason"))
            ):
                existing = client._request("GET", f"/api/scheduled-tasks/{schedule_id}")
                if isinstance(existing, dict):
                    merged = dict(existing)
                    if any(k in body for k in ("run_at", "cron", "interval_seconds")):
                        for k in ("run_at", "cron", "interval_seconds"):
                            merged[k] = None
                    merged.update(body)
                    _enforce_recurring_chat_turn_probe_gate(merged)
            data = client._request("PATCH", f"/api/scheduled-tasks/{schedule_id}", json=body)
    except HubError as e:
        raise click.ClickException(str(e)) from e
    emit(data, cli_main.as_json(ctx))


@schedule.command("delete")
@click.argument("schedule_id")
@click.pass_context
def schedule_delete(ctx: click.Context, schedule_id: str) -> None:
    """Delete a scheduled task."""
    try:
        with cli_main.get_client(ctx) as client:
            client.delete_scheduled_task(schedule_id)
    except HubError as e:
        raise click.ClickException(str(e)) from e
    if cli_main.as_json(ctx):
        emit({"ok": True, "schedule_id": schedule_id}, True)
    else:
        click.echo(f"deleted {schedule_id}")


@schedule.command("run")
@click.argument("schedule_id")
@click.pass_context
def schedule_run(ctx: click.Context, schedule_id: str) -> None:
    """Fire a scheduled task immediately."""
    try:
        with cli_main.get_client(ctx) as client:
            data = client.run_scheduled_task(schedule_id)
    except HubError as e:
        raise click.ClickException(str(e)) from e
    emit(data, cli_main.as_json(ctx))


@schedule.command("runs")
@click.argument("schedule_id", required=False, default=None)
@click.option(
    "--cancel",
    "cancel_run_id",
    default=None,
    help="Cancel one scheduled run by RUN_ID.",
)
@click.option(
    "--clear",
    is_flag=True,
    default=False,
    help="Cancel all queued/waiting occurrences of SCHEDULE_ID.",
)
@click.pass_context
def schedule_runs(
    ctx: click.Context,
    schedule_id: Optional[str],
    cancel_run_id: Optional[str],
    clear: bool,
) -> None:
    """List durable runs of a schedule, cancel one run (--cancel), or clear backlog (--clear)."""
    if cancel_run_id and clear:
        raise click.UsageError("Pass either --cancel RUN_ID or --clear, not both.")
    if cancel_run_id:
        try:
            with cli_main.get_client(ctx) as client:
                data = client.cancel_scheduled_task_run(cancel_run_id)
        except HubError as e:
            raise click.ClickException(str(e)) from e
        emit(data, cli_main.as_json(ctx))
        return

    if not schedule_id:
        raise click.UsageError("SCHEDULE_ID is required unless --cancel RUN_ID is passed.")

    if clear:
        try:
            with cli_main.get_client(ctx) as client:
                data = client.clear_scheduled_task_backlog(schedule_id)
        except HubError as e:
            raise click.ClickException(str(e)) from e
        emit(data, cli_main.as_json(ctx))
        if not cli_main.as_json(ctx):
            click.echo(f"cancelled {data.get('cancelled', 0)} queued run(s)")
        return

    try:
        with cli_main.get_client(ctx) as client:
            data = client.list_scheduled_task_runs(schedule_id)
    except HubError as e:
        raise click.ClickException(str(e)) from e
    if cli_main.as_json(ctx):
        emit(data, True)
        return
    rows = [
        {
            "scheduled_for": item.get("scheduled_for", ""),
            "status": item.get("status", ""),
            "id": item.get("id", ""),
            "error": truncate(item.get("error") or item.get("waiting_reason") or "", 60),
        }
        for item in data or []
    ]
    print_rows(rows, RUN_COLUMNS)
