"""CLI commands for Agent execution timing & system bottleneck analytics."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Optional

import click

from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubError
from claude_hub.models.schema_domains.session_timing import (
    SessionTimingReport,
    TaskTimingReport,
    TimingComparisonReport,
    TimingInsightsReport,
    TimingOverviewReport,
)
from claude_hub.services.session_timing import (
    analyze_session_timing_sync,
    analyze_task_timing_sync,
    analyze_timing_overview_sync,
)
from claude_hub.services.session_timing_diagnosis import (
    render_overview_html,
    render_overview_markdown,
    render_session_html,
    render_session_markdown,
    render_task_markdown,
)
from claude_hub.services.session_timing_forensics import (
    analyze_forensic_insights_sync,
    compare_timing_windows_sync,
    render_comparison_markdown,
    render_insights_markdown,
)


@click.group()
def timing() -> None:
    """Inspect Agent execution timing and system bottlenecks from Hub traces."""


@timing.command("overview")
@click.option(
    "--range",
    "time_range",
    default="7d",
    type=click.Choice(["today", "7d", "30d", "all"], case_sensitive=False),
    show_default=True,
    help="Time window to analyze.",
)
@click.option("--workspace", "workspace_id", default=None, help="Filter by Workspace ID.")
@click.option(
    "--provider",
    default=None,
    help="Filter by provider (maso, codex, cursor, claude, antigravity).",
)
@click.option("--origin", default=None, help="Filter by turn origin (web, feishu, goal, ...).")
@click.option(
    "--include-automated",
    is_flag=True,
    default=False,
    help="Include scheduled/goal/workspace automated turns.",
)
@click.option("--no-archived", is_flag=True, default=False, help="Exclude archived sessions.")
@click.option(
    "--idle-threshold",
    "idle_threshold_seconds",
    default=1800,
    type=int,
    show_default=True,
    help="Inter-turn gap threshold in seconds.",
)
@click.option(
    "--limit",
    "max_sessions",
    default=200,
    type=int,
    show_default=True,
    help="Maximum recent sessions to analyze.",
)
@click.option("--tz", default=None, help="IANA timezone (e.g. Asia/Shanghai).")
@click.option("--as-of", "as_of_date", default=None, help="Optional YYYY-MM-DD reference date.")
@click.option(
    "--db-path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Analyze a local SQLite storage.sqlite3 directly in strict read-only mode (no HTTP server required).",
)
@click.option(
    "--html",
    "html_out",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write a self-contained offline HTML timing dashboard to this file.",
)
@click.option(
    "--markdown", "as_markdown", is_flag=True, default=False, help="Emit Markdown report."
)
@click.pass_context
def timing_overview(
    ctx: click.Context,
    time_range: str,
    workspace_id: Optional[str],
    provider: Optional[str],
    origin: Optional[str],
    include_automated: bool,
    no_archived: bool,
    idle_threshold_seconds: int,
    max_sessions: int,
    tz: Optional[str],
    as_of_date: Optional[str],
    db_path: Optional[Path],
    html_out: Optional[Path],
    as_markdown: bool,
) -> None:
    """Analyze Agent timing and system bottlenecks across recent sessions."""
    try:
        if db_path is not None:
            report = analyze_timing_overview_sync(
                time_range=time_range,
                workspace_id=workspace_id,
                provider=provider,
                origin=origin,
                include_archived=not no_archived,
                include_automated=include_automated,
                idle_threshold_seconds=idle_threshold_seconds,
                max_sessions=max_sessions,
                tz=tz,
                as_of_date=as_of_date,
                db_path=db_path,
            )
        else:
            with cli_main.get_client(ctx) as client:
                raw = client.get_timing_overview(
                    {
                        "range": time_range,
                        "workspace_id": workspace_id,
                        "provider": provider,
                        "origin": origin,
                        "include_archived": not no_archived,
                        "include_automated": include_automated,
                        "idle_threshold_seconds": idle_threshold_seconds,
                        "max_sessions": max_sessions,
                        "tz": tz,
                        "as_of_date": as_of_date,
                    }
                )
            report = TimingOverviewReport.model_validate(raw)
    except (HubError, FileNotFoundError, OSError, ValueError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc

    if html_out is not None:
        html_out.parent.mkdir(parents=True, exist_ok=True)
        html_out.write_text(render_overview_html(report), encoding="utf-8")
        if not cli_main.as_json(ctx):
            click.echo(f"Wrote HTML report: {html_out}", err=True)

    if cli_main.as_json(ctx):
        click.echo(json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False))
    elif as_markdown or True:
        click.echo(render_overview_markdown(report), nl=False)


@timing.command("session")
@click.argument("session_or_tab_id")
@click.option(
    "--idle-threshold",
    "idle_threshold_seconds",
    default=1800,
    type=int,
    show_default=True,
    help="Inter-turn gap threshold in seconds.",
)
@click.option(
    "--no-children", is_flag=True, default=False, help="Skip linked Hub child subagent rollups."
)
@click.option(
    "--db-path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Analyze a local SQLite storage.sqlite3 directly in strict read-only mode.",
)
@click.option(
    "--html",
    "html_out",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write a self-contained offline HTML session waterfall dashboard to this file.",
)
@click.option(
    "--markdown", "as_markdown", is_flag=True, default=False, help="Emit Markdown report."
)
@click.pass_context
def timing_session(
    ctx: click.Context,
    session_or_tab_id: str,
    idle_threshold_seconds: int,
    no_children: bool,
    db_path: Optional[Path],
    html_out: Optional[Path],
    as_markdown: bool,
) -> None:
    """Analyze one Chat tab or ManagedSession in detail."""
    try:
        if db_path is not None:
            report = analyze_session_timing_sync(
                session_or_tab_id,
                idle_threshold_seconds=idle_threshold_seconds,
                include_children=not no_children,
                db_path=db_path,
            )
        else:
            with cli_main.get_client(ctx) as client:
                raw = client.get_session_timing(
                    session_or_tab_id,
                    {
                        "idle_threshold_seconds": idle_threshold_seconds,
                        "include_children": not no_children,
                    },
                )
            report = SessionTimingReport.model_validate(raw)
    except (HubError, KeyError, FileNotFoundError, OSError, ValueError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc

    if html_out is not None:
        html_out.parent.mkdir(parents=True, exist_ok=True)
        html_out.write_text(render_session_html(report), encoding="utf-8")
        if not cli_main.as_json(ctx):
            click.echo(f"Wrote HTML report: {html_out}", err=True)

    if cli_main.as_json(ctx):
        click.echo(json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False))
    elif as_markdown or True:
        click.echo(render_session_markdown(report), nl=False)


@timing.command("task")
@click.argument("task_id")
@click.option(
    "--idle-threshold",
    "idle_threshold_seconds",
    default=1800,
    type=int,
    show_default=True,
    help="Inter-turn gap threshold in seconds.",
)
@click.option(
    "--db-path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Analyze a local SQLite storage.sqlite3 directly in strict read-only mode.",
)
@click.option(
    "--markdown", "as_markdown", is_flag=True, default=False, help="Emit Markdown report."
)
@click.pass_context
def timing_task(
    ctx: click.Context,
    task_id: str,
    idle_threshold_seconds: int,
    db_path: Optional[Path],
    as_markdown: bool,
) -> None:
    """Analyze a Workspace Task (worker, reviewer, queue/review/acceptance waits)."""
    try:
        if db_path is not None:
            report = analyze_task_timing_sync(
                task_id,
                idle_threshold_seconds=idle_threshold_seconds,
                db_path=db_path,
            )
        else:
            with cli_main.get_client(ctx) as client:
                raw = client.get_task_timing(
                    task_id, {"idle_threshold_seconds": idle_threshold_seconds}
                )
            report = TaskTimingReport.model_validate(raw)
    except (HubError, KeyError, FileNotFoundError, OSError, ValueError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc

    if cli_main.as_json(ctx):
        click.echo(json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False))
    elif as_markdown or True:
        click.echo(render_task_markdown(report), nl=False)


@timing.command("insights")
@click.option(
    "--range",
    "time_range",
    default="7d",
    type=click.Choice(["today", "7d", "30d", "all"], case_sensitive=False),
    show_default=True,
    help="Time window to mine.",
)
@click.option("--provider", default=None, help="Filter by provider.")
@click.option("--include-automated", is_flag=True, default=False)
@click.option("--tz", default=None, help="IANA timezone (e.g. Asia/Shanghai).")
@click.option("--as-of", "as_of_date", default=None, help="Optional YYYY-MM-DD reference date.")
@click.option("--start-date", default=None, help="Explicit window start YYYY-MM-DD.")
@click.option("--end-date", default=None, help="Explicit window end YYYY-MM-DD.")
@click.option(
    "--db-path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Analyze a local SQLite storage.sqlite3 directly in strict read-only mode.",
)
@click.option("--markdown", "as_markdown", is_flag=True, default=False)
@click.pass_context
def timing_insights(
    ctx: click.Context,
    time_range: str,
    provider: Optional[str],
    include_automated: bool,
    tz: Optional[str],
    as_of_date: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
    db_path: Optional[Path],
    as_markdown: bool,
) -> None:
    """Mine concrete root-cause playbooks & forensic evidence from real trace payloads."""
    try:
        if db_path is not None:
            report = analyze_forensic_insights_sync(
                time_range=time_range,
                provider=provider,
                include_automated=include_automated,
                tz=tz,
                as_of_date=as_of_date,
                start_date=start_date,
                end_date=end_date,
                db_path=db_path,
            )
        else:
            with cli_main.get_client(ctx) as client:
                raw = client.get_timing_insights(
                    {
                        "range": time_range,
                        "provider": provider,
                        "include_automated": include_automated,
                        "tz": tz,
                        "as_of_date": as_of_date,
                        "start_date": start_date,
                        "end_date": end_date,
                    }
                )
            report = TimingInsightsReport.model_validate(raw)
    except (HubError, KeyError, FileNotFoundError, OSError, ValueError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc

    if cli_main.as_json(ctx):
        click.echo(json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False))
    elif as_markdown or True:
        click.echo(render_insights_markdown(report), nl=False)


@timing.command("compare")
@click.option("--days", default=7, type=int, show_default=True, help="Window span in days.")
@click.option("--before-start", default=None, help="Before window start YYYY-MM-DD.")
@click.option("--before-end", default=None, help="Before window end YYYY-MM-DD.")
@click.option("--after-start", default=None, help="After window start YYYY-MM-DD.")
@click.option("--after-end", default=None, help="After window end YYYY-MM-DD.")
@click.option("--provider", default=None, help="Filter by provider.")
@click.option("--include-automated", is_flag=True, default=False)
@click.option("--tz", default=None, help="IANA timezone (e.g. Asia/Shanghai).")
@click.option("--as-of", "as_of_date", default=None, help="Reference end date YYYY-MM-DD.")
@click.option("--min-turns", "min_turns_guardrail", default=20, type=int, show_default=True)
@click.option(
    "--db-path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Analyze a local SQLite storage.sqlite3 directly in strict read-only mode.",
)
@click.option("--markdown", "as_markdown", is_flag=True, default=False)
@click.pass_context
def timing_compare(
    ctx: click.Context,
    days: int,
    before_start: Optional[str],
    before_end: Optional[str],
    after_start: Optional[str],
    after_end: Optional[str],
    provider: Optional[str],
    include_automated: bool,
    tz: Optional[str],
    as_of_date: Optional[str],
    min_turns_guardrail: int,
    db_path: Optional[Path],
    as_markdown: bool,
) -> None:
    """Compare Before vs After windows to verify optimization effects objectively."""
    try:
        if db_path is not None:
            report = compare_timing_windows_sync(
                days=days,
                before_start=before_start,
                before_end=before_end,
                after_start=after_start,
                after_end=after_end,
                provider=provider,
                include_automated=include_automated,
                tz=tz,
                as_of_date=as_of_date,
                min_turns_guardrail=min_turns_guardrail,
                db_path=db_path,
            )
        else:
            with cli_main.get_client(ctx) as client:
                raw = client.get_timing_compare(
                    {
                        "days": days,
                        "before_start": before_start,
                        "before_end": before_end,
                        "after_start": after_start,
                        "after_end": after_end,
                        "provider": provider,
                        "include_automated": include_automated,
                        "tz": tz,
                        "as_of_date": as_of_date,
                        "min_turns_guardrail": min_turns_guardrail,
                    }
                )
            report = TimingComparisonReport.model_validate(raw)
    except (HubError, KeyError, FileNotFoundError, OSError, ValueError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc

    if cli_main.as_json(ctx):
        click.echo(json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False))
    elif as_markdown or True:
        click.echo(render_comparison_markdown(report), nl=False)
