"""Top-level ``wait-for`` command — native zero-token async condition wait.

Registers an auto-deleting, bounded-timeout probe schedule on the Hub backend
and exits immediately (<0.2s) so the calling agent can end its turn instead of
blocking in a synchronous ``sleep`` / ``while`` loop.
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any, Dict, Optional

import click

from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubError
from claude_hub.cli.commands.schedule import PROBE_TRIGGER_CHOICES, parse_duration_seconds
from claude_hub.cli.output import emit

_SLUG_RE = re.compile(r"[^a-zA-Z0-9]+")


def _default_wait_name(cmd: str) -> str:
    slug = _SLUG_RE.sub("-", cmd.strip()).strip("-").lower()
    if not slug:
        slug = "condition"
    return f"wait-for-{slug[:36]}"


def _local_naive_now() -> datetime:
    return datetime.now().astimezone().replace(tzinfo=None)


@click.command("wait-for")
@click.option(
    "--cmd",
    required=True,
    help="Shell command polled at zero LLM token cost until the trigger condition matches.",
)
@click.option(
    "--every",
    default="30s",
    show_default=True,
    help="Probe check interval (e.g. 10s, 30s, 2m, or integer seconds).",
)
@click.option(
    "--timeout",
    default="2h",
    show_default=True,
    help="Maximum wait duration before sending a timeout notice and cleaning up (e.g. 30m, 2h).",
)
@click.option(
    "--trigger-on",
    type=click.Choice(PROBE_TRIGGER_CHOICES),
    default="zero",
    show_default=True,
    help="Condition that wakes this Chat (default: zero = command exits 0).",
)
@click.option(
    "--probe-timeout",
    type=click.IntRange(1, 55),
    default=30,
    show_default=True,
    help="Per-probe command timeout in seconds (1-55).",
)
@click.option(
    "--cwd",
    "probe_cwd",
    default=None,
    help="Working directory for --cmd (defaults to current working directory).",
)
@click.option(
    "--tab-id",
    default=None,
    help="Target Chat tab ID (defaults to $CLAUDE_HUB_TAB_ID).",
)
@click.option(
    "--name",
    default=None,
    help="Optional schedule name (auto-generated from --cmd if omitted).",
)
@click.option(
    "--message",
    required=True,
    help="Instruction delivered to the Chat once the condition is satisfied.",
)
@click.pass_context
def wait_for(
    ctx: click.Context,
    cmd: str,
    every: str,
    timeout: str,
    trigger_on: str,
    probe_timeout: int,
    probe_cwd: Optional[str],
    tab_id: Optional[str],
    name: Optional[str],
    message: str,
) -> None:
    """Wait asynchronously for a shell condition at zero LLM token cost."""
    clean_cmd = cmd.strip()
    if not clean_cmd:
        raise click.UsageError("--cmd must not be empty.")
    clean_message = message.strip()
    if not clean_message:
        raise click.UsageError("--message must not be empty.")

    interval_seconds = parse_duration_seconds(every, option_name="--every")
    timeout_seconds = parse_duration_seconds(timeout, option_name="--timeout")
    if timeout_seconds < interval_seconds:
        raise click.UsageError(
            f"--timeout ({timeout}) must be greater than or equal to --every ({every})."
        )

    effective_tab = (tab_id or "").strip() or os.environ.get("CLAUDE_HUB_TAB_ID", "").strip()
    if not effective_tab:
        raise click.UsageError(
            "Missing --tab-id (and $CLAUDE_HUB_TAB_ID is not set in the environment)."
        )

    effective_cwd = (probe_cwd or "").strip() or os.getcwd()
    effective_name = (name or "").strip() or _default_wait_name(clean_cmd)
    now = _local_naive_now()
    # Round up fractional seconds so `--timeout == --every` never expires before the first tick.
    pad_second = 1 if now.microsecond > 0 else 0
    expires_at = datetime.fromtimestamp(now.timestamp() + timeout_seconds + pad_second).replace(
        microsecond=0
    )

    body: Dict[str, Any] = {
        "name": effective_name,
        "kind": "chat_turn",
        "enabled": True,
        "interval_seconds": interval_seconds,
        "tab_id": effective_tab,
        "message": clean_message,
        "probe_cmd": clean_cmd,
        "probe_cwd": effective_cwd,
        "probe_timeout_seconds": probe_timeout,
        "probe_trigger_on": trigger_on,
        "auto_delete_after_trigger": True,
        "expires_at": expires_at.isoformat(),
    }

    try:
        with cli_main.get_client(ctx) as client:
            data = client._request("POST", "/api/scheduled-tasks", json=body)
    except HubError as exc:
        raise click.ClickException(str(exc)) from exc

    if cli_main.as_json(ctx):
        emit(data, True)
        return

    schedule_id = data.get("id", "") if isinstance(data, dict) else ""
    click.echo(
        f"Registered wait-for schedule {schedule_id} "
        f"(every={interval_seconds}s, trigger_on={trigger_on}, expires_at={expires_at.isoformat()})."
    )
    click.echo(
        "后台零 Token 探针已接管监控，请结束当前轮次等待条件满足后自动唤醒，勿继续同步轮询。"
    )
