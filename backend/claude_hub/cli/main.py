"""Root Click group and shared CLI helpers for ``claude-hub``."""

from __future__ import annotations

import difflib
import json
import sys
from contextvars import ContextVar
from typing import Any, Dict, List, Optional, Sequence, Tuple

import click

from claude_hub.cli.client import HubClient
from claude_hub.cli.commands.common import lifecycle_group_help
from claude_hub.cli.config import (
    DEFAULT_BASE_URL,
    DEFAULT_CONFIG_PATH,
    Settings,
    resolve_settings,
)
from claude_hub.cli.output import reset_full_output, set_full_output


def get_client(ctx: click.Context) -> HubClient:
    """Build a configured :class:`HubClient` from resolved CLI settings.

    Tests may monkeypatch this function to inject an ``httpx.MockTransport``.
    """
    settings: Settings = ctx.obj
    return HubClient(
        base_url=settings.base_url,
        token=settings.token,
        cookie=settings.cookie,
        verbose=settings.verbose,
    )


def as_json(ctx: click.Context) -> bool:
    """Return whether JSON output was requested for this invocation."""
    settings: Settings = ctx.obj
    return settings.json_output


_JSON_OUTPUT: ContextVar[bool] = ContextVar("claude_hub_cli_json_output", default=False)
_CAPTURE_EXPLICIT_EXIT: ContextVar[bool] = ContextVar(
    "claude_hub_cli_capture_explicit_exit", default=False
)


class _ExplicitClickExit(Exception):
    """Carry an explicit ``ctx.exit`` through Click's non-standalone main."""

    def __init__(self, exit_code: int) -> None:
        super().__init__(exit_code)
        self.exit_code = exit_code


class FuzzyClickGroup(click.Group):
    """Click Group that suggests close matching commands on unknown subcommands."""

    _ALIAS_HINTS: Dict[str, Tuple[str, ...]] = {}

    def resolve_command(
        self, ctx: click.Context, args: List[str]
    ) -> Tuple[Optional[str], Optional[click.Command], List[str]]:
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError:
            if not args or args[0].startswith("-"):
                raise
            raw = args[0]
            valid = self.list_commands(ctx)
            suggestions: List[str] = []
            for hint in self._ALIAS_HINTS.get(raw.lower(), ()):
                if hint not in suggestions:
                    suggestions.append(hint)
            for match in difflib.get_close_matches(raw.lower(), valid, n=3, cutoff=0.5):
                if match not in suggestions:
                    suggestions.append(match)
            if suggestions:
                joined = ", ".join(suggestions)
                raise click.UsageError(
                    f"No such command '{raw}'. Did you mean: {joined}?",
                    ctx=ctx,
                ) from None
            raise


class _MachineReadableGroup(FuzzyClickGroup):
    """Keep JSON-mode failures parseable without changing Click exit semantics."""

    _ALIAS_HINTS: Dict[str, Tuple[str, ...]] = {
        "wait": ("wait-for",),
        "waitfor": ("wait-for",),
        "watch": ("schedule watch",),
        "status": ("tab status", "task status", "dot status"),
        "agents": ("agent",),
        "schedules": ("schedule",),
        "tasks": ("task",),
        "sessions": ("session",),
        "tabs": ("tab",),
        "workspaces": ("workspace",),
    }

    def _parse_root_json_output(
        self,
        args: Sequence[str],
        prog_name: Optional[str],
        extra: dict[str, Any],
    ) -> bool:
        """Resolve the root JSON option with Click's parser in resilient mode."""
        parse_extra = dict(extra)
        parse_extra["resilient_parsing"] = True
        try:
            with self.make_context(prog_name or "claude-hub", list(args), **parse_extra) as ctx:
                return bool(ctx.params.get("json_output", False))
        except click.ClickException:
            return False

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except click.exceptions.Exit as exc:
            if _CAPTURE_EXPLICIT_EXIT.get():
                raise _ExplicitClickExit(exc.exit_code) from exc
            raise

    def main(
        self,
        args: Optional[Sequence[str]] = None,
        prog_name: Optional[str] = None,
        complete_var: Optional[str] = None,
        standalone_mode: bool = True,
        windows_expand_args: bool = True,
        **extra: Any,
    ) -> Any:
        if not standalone_mode:
            return super().main(
                args=args,
                prog_name=prog_name,
                complete_var=complete_var,
                standalone_mode=False,
                windows_expand_args=windows_expand_args,
                **extra,
            )

        raw_args = list(args) if args is not None else sys.argv[1:]
        json_token = _JSON_OUTPUT.set(self._parse_root_json_output(raw_args, prog_name, extra))
        exit_token = _CAPTURE_EXPLICIT_EXIT.set(True)
        try:
            try:
                super().main(
                    args=raw_args,
                    prog_name=prog_name,
                    complete_var=complete_var,
                    standalone_mode=False,
                    windows_expand_args=windows_expand_args,
                    **extra,
                )
            except _ExplicitClickExit as exc:
                raise SystemExit(exc.exit_code) from exc
            except click.ClickException as exc:
                if _JSON_OUTPUT.get():
                    click.echo(
                        json.dumps(
                            {
                                "ok": False,
                                "error": exc.format_message(),
                                "exit_code": exc.exit_code,
                            },
                            ensure_ascii=False,
                        ),
                        err=True,
                    )
                else:
                    exc.show()
                raise SystemExit(exc.exit_code) from exc
            except click.Abort as exc:
                if _JSON_OUTPUT.get():
                    click.echo(
                        json.dumps({"ok": False, "error": "Aborted.", "exit_code": 1}),
                        err=True,
                    )
                else:
                    click.echo("Aborted!", err=True)
                raise SystemExit(1) from exc
            raise SystemExit(0)
        finally:
            _CAPTURE_EXPLICIT_EXIT.reset(exit_token)
            _JSON_OUTPUT.reset(json_token)


@click.group(
    cls=_MachineReadableGroup,
    help=lifecycle_group_help("Claude Hub command-line interface."),
)
@click.option(
    "--base-url",
    envvar="CLAUDE_HUB_URL",
    default=None,
    help=(
        "Hub base URL. Falls back to CLAUDE_HUB_URL, then config "
        "[default].base_url, then a URL derived from CLAUDE_HUB_HOST/"
        "CLAUDE_HUB_PORT (IPv6 literals are bracketed). With none set, probes "
        f"/health on 127.0.0.1 and [::1] (port from CLAUDE_HUB_PORT, default "
        f"{DEFAULT_BASE_URL})."
    ),
)
@click.option(
    "--token",
    envvar="CLAUDE_HUB_TOKEN",
    default=None,
    help="Session token sent as the claude_hub_session cookie.",
)
@click.option(
    "--cookie",
    default=None,
    help='Raw cookie header string ("k=v; k2=v2"). Overridden by --token.',
)
@click.option("--json/--no-json", "json_output", default=False, help="Force JSON output.")
@click.option(
    "--full/--no-full",
    "full_output",
    default=False,
    help="Disable default 8KB head/tail truncation for human text output.",
)
@click.option(
    "--config",
    envvar="CLAUDE_HUB_CONFIG",
    default=None,
    help=f"Path to TOML config (default {DEFAULT_CONFIG_PATH}).",
)
@click.option("-v", "--verbose", is_flag=True, default=False, help="Log requests to stderr.")
@click.pass_context
def cli(
    ctx: click.Context,
    base_url: Optional[str],
    token: Optional[str],
    cookie: Optional[str],
    json_output: bool,
    full_output: bool,
    config: Optional[str],
    verbose: bool,
) -> None:
    """Root CLI entry (help text lives on the Click group decorator)."""
    full_token = set_full_output(full_output)
    ctx.call_on_close(lambda: reset_full_output(full_token))
    ctx.obj = resolve_settings(
        base_url=base_url,
        token=token,
        cookie=cookie,
        json_output=json_output,
        verbose=verbose,
        config_path=config,
    )


def _register() -> None:
    """Attach subcommand groups. Imported here to avoid circular imports."""
    from claude_hub.cli.commands.dot import dot
    from claude_hub.cli.commands.feishu import feishu
    from claude_hub.cli.commands.lessons import lessons
    from claude_hub.cli.commands.rest import api, auth, quota, remote, tab
    from claude_hub.cli.commands.schedule import schedule
    from claude_hub.cli.commands.search import search
    from claude_hub.cli.commands.sessions import session
    from claude_hub.cli.commands.subagents import agent
    from claude_hub.cli.commands.tasks import task
    from claude_hub.cli.commands.timing import timing
    from claude_hub.cli.commands.wait_for import wait_for
    from claude_hub.cli.commands.workspaces import workspace

    cli.add_command(workspace)
    cli.add_command(task)
    cli.add_command(agent)
    cli.add_command(session)
    cli.add_command(lessons)
    cli.add_command(dot)
    cli.add_command(schedule)
    cli.add_command(wait_for)
    cli.add_command(tab)
    cli.add_command(search)
    cli.add_command(feishu)
    cli.add_command(quota)
    cli.add_command(timing)
    cli.add_command(remote)
    cli.add_command(auth)
    cli.add_command(api)


_register()
