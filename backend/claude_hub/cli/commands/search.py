"""Top-level ``search`` command — fast global search over Chats, Tasks, branches, and MR/Arena links."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

import click

from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubError
from claude_hub.cli.output import echo_text, emit, truncate
from claude_hub.services.agent_stream.redaction import mask_secrets

SEARCH_SCOPES = ("all", "chats", "tasks", "links")
_MAX_QUERY_LEN = 256


def _clean_text(value: Any, *, width: int = 160) -> str:
    """Mask secrets, strip ANSI/control chars, and cap display width."""
    if value is None:
        return ""
    return truncate(mask_secrets(str(value)), width=width)


def _short_ts(value: Any) -> str:
    """Format an ISO-8601 timestamp into a compact UTC string (``YYYY-MM-DD HH:MMZ``)."""
    raw = str(value or "").strip()
    if not raw:
        return "-"
    try:
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%MZ")
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return _clean_text(raw, width=19) or "-"


def _format_elapsed_ms(value: Any) -> str:
    if isinstance(value, (int, float)):
        return f"{value:g}ms"
    return "?ms"


def _format_chat_hit(index: int, item: Mapping[str, Any]) -> List[str]:
    status = _clean_text(item.get("status") or "chat", width=24) or "chat"
    title = _clean_text(item.get("title") or "Untitled", width=100) or "Untitled"
    tab_id = _clean_text(item.get("id") or "", width=80)
    updated = _short_ts(item.get("updated_at"))
    ws_label = _clean_text(item.get("workspace_name") or item.get("workspace_id") or "-", width=60)
    meta = [f"id={tab_id}", f"updated={updated}", f"ws={ws_label}"]
    branch = _clean_text(item.get("branch"), width=80)
    if branch:
        meta.append(f"branch={branch}")
    lines = [f"{index}. [chat/{status}] {title} ({', '.join(meta)})"]
    snippet = _clean_text(item.get("snippet"), width=180)
    if snippet:
        lines.append(f"   {snippet}")
    if tab_id:
        lines.append(f"   -> claude-hub tab history {tab_id}")
    return lines


def _format_task_hit(index: int, item: Mapping[str, Any]) -> List[str]:
    status = _clean_text(item.get("status") or "task", width=32) or "task"
    title = _clean_text(item.get("title") or "Untitled", width=100) or "Untitled"
    task_id = _clean_text(item.get("id") or "", width=80)
    updated = _short_ts(item.get("updated_at"))
    branch = _clean_text(item.get("branch") or "-", width=80) or "-"
    meta = [f"id={task_id}", f"updated={updated}", f"branch={branch}"]
    ws_label = _clean_text(item.get("workspace_name") or item.get("workspace_id"), width=60)
    if ws_label:
        meta.append(f"ws={ws_label}")
    lines = [f"{index}. [task/{status}] {title} ({', '.join(meta)})"]
    snippet = _clean_text(item.get("snippet"), width=180)
    if snippet:
        lines.append(f"   {snippet}")
    if task_id:
        lines.append(f"   -> claude-hub task status {task_id} --brief")
    return lines


def _format_link_hit(index: int, item: Mapping[str, Any]) -> List[str]:
    kind_tag = _clean_text(item.get("link_kind") or item.get("status") or "url", width=24) or "url"
    title = _clean_text(item.get("title"), width=100)
    url = _clean_text(item.get("url"), width=240)
    if title and url and title != url:
        headline = f"{title} — {url}"
    else:
        headline = url or title or "(link)"

    meta: List[str] = []
    updated = _short_ts(item.get("updated_at"))
    if updated != "-":
        meta.append(f"updated={updated}")
    mr_state = _clean_text(item.get("mr_state"), width=24)
    if mr_state:
        meta.append(f"state={mr_state}")
    mr_ci = _clean_text(item.get("mr_ci_status"), width=24)
    if mr_ci:
        meta.append(f"ci={mr_ci}")
    branch = _clean_text(item.get("branch"), width=80)
    if branch:
        meta.append(f"branch={branch}")
    ws_label = _clean_text(item.get("workspace_name") or item.get("workspace_id"), width=60)
    if ws_label:
        meta.append(f"ws={ws_label}")
    meta_suffix = f" ({', '.join(meta)})" if meta else ""

    lines = [f"{index}. [link/{kind_tag}] {headline}{meta_suffix}"]

    context_snippet = _clean_text(item.get("context_snippet"), width=180)
    source_title = _clean_text(item.get("source_title"), width=100)
    if context_snippet and context_snippet != title and context_snippet != source_title:
        lines.append(f"   {context_snippet}")

    source_kind = _clean_text(item.get("source_kind"), width=24)
    source_id = _clean_text(item.get("source_id"), width=80)
    related_count = item.get("related_sources_count")
    extra_sources = (
        f", +{related_count - 1} more"
        if isinstance(related_count, int) and related_count > 1
        else ""
    )
    if source_kind and source_id:
        source_label = f' "{source_title}"' if source_title else ""
        lines.append(f"   linked: {source_kind}{source_label} (id={source_id}{extra_sources})")
        if source_kind == "chat":
            lines.append(f"   -> claude-hub tab history {source_id}")
        elif source_kind == "task":
            lines.append(f"   -> claude-hub task status {source_id} --brief")
    elif source_title:
        lines.append(f"   linked: {source_title}")
    return lines


def format_search_results(data: Mapping[str, Any], *, scope: str) -> str:
    """Render ``GET /api/search`` payload as a compact, secret-safe text digest."""
    query = _clean_text(data.get("query") or "", width=120)
    elapsed = _format_elapsed_ms(data.get("elapsed_ms"))
    raw_results = data.get("results")
    results = raw_results if isinstance(raw_results, list) else []
    total = data.get("total")
    hit_count = total if isinstance(total, int) else len(results)

    if not results:
        return f'No matches for "{query}" (scope={scope}, {elapsed}).'

    hit_word = "hit" if hit_count == 1 else "hits"
    lines: List[str] = [f'Search "{query}" (scope={scope}, {hit_count} {hit_word}, {elapsed}):']
    for idx, entry in enumerate(results, start=1):
        if not isinstance(entry, Mapping):
            lines.append(f"{idx}. {_clean_text(entry, width=160)}")
            continue
        kind = str(entry.get("kind") or "").strip().lower()
        if kind == "chat":
            lines.extend(_format_chat_hit(idx, entry))
        elif kind == "task":
            lines.extend(_format_task_hit(idx, entry))
        elif kind == "link":
            lines.extend(_format_link_hit(idx, entry))
        else:
            label = _clean_text(entry.get("title") or entry.get("id") or entry, width=120)
            lines.append(f"{idx}. [{kind or 'item'}] {label}")
    return "\n".join(lines)


@click.command("search")
@click.argument("query")
@click.option(
    "--scope",
    type=click.Choice(SEARCH_SCOPES, case_sensitive=False),
    default="all",
    show_default=True,
    help="Result category filter.",
)
@click.option(
    "-w",
    "--workspace",
    "--workspace-id",
    "workspace_id",
    default=None,
    help="Optional Workspace ID filter.",
)
@click.option(
    "--include-archived/--no-archived",
    "include_archived",
    default=True,
    show_default=True,
    help="Include archived Chats in search results.",
)
@click.option(
    "--hot-hours",
    type=click.FloatRange(0.0, 8760.0),
    default=48.0,
    show_default=True,
    help="Hours window classifying active vs dormant Chats.",
)
@click.option(
    "-n",
    "--limit",
    type=click.IntRange(1, 100),
    default=15,
    show_default=True,
    help="Maximum number of results to return (1-100).",
)
@click.pass_context
def search(
    ctx: click.Context,
    query: str,
    scope: str,
    workspace_id: Optional[str],
    include_archived: bool,
    hot_hours: float,
    limit: int,
) -> None:
    """Search Chats, Workspace Tasks, branches, and MR/Arena links on demand."""
    clean_query = query.strip()
    if not clean_query or "\x00" in clean_query:
        raise click.UsageError("QUERY must be non-empty and must not contain NUL bytes.")
    if len(clean_query) > _MAX_QUERY_LEN:
        raise click.UsageError(f"QUERY must not exceed {_MAX_QUERY_LEN} characters.")

    normalized_scope = scope.lower()
    clean_workspace_id = workspace_id.strip() if isinstance(workspace_id, str) else None
    if clean_workspace_id == "":
        clean_workspace_id = None

    try:
        with cli_main.get_client(ctx) as client:
            data = client.search(
                clean_query,
                scope=normalized_scope,
                workspace_id=clean_workspace_id,
                include_archived=include_archived,
                hot_hours=hot_hours,
                limit=limit,
            )
    except HubError as exc:
        raise click.ClickException(str(exc)) from exc

    if cli_main.as_json(ctx):
        emit(data, True)
        return
    if isinstance(data, Mapping):
        echo_text(format_search_results(data, scope=normalized_scope))
    else:
        emit(data, False)
