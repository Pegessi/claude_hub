"""``dot`` command group — Dot's memory, focus, work, patrol, and delegation."""

from __future__ import annotations

import base64
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import click

from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubError
from claude_hub.cli.commands.common import resolve_workspace_id
from claude_hub.cli.output import echo_text, emit, print_rows, truncate

_JOURNAL_ENTRY_HEADER_RE = re.compile(r"(?m)^## \d{2}:\d{2} · \w+[ \t]*$")

CARD_KINDS = ["user", "work", "knowledge", "concept"]
AGENT_TYPES = ["codex", "claude", "cursor", "traex", "maso", "antigravity"]
TASK_MODES = ["direct", "reviewed", "autonomous", "subagent"]
RECIPES = ["standard", "triage_diagnose", "spec_implement_review", "eval_and_report"]


def _call(
    ctx: click.Context,
    method: str,
    path: str,
    *,
    json: Any = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: Optional[float] = None,
) -> Any:
    try:
        with cli_main.get_client(ctx) as client:
            full_path = path if path.startswith("/api/") else f"/api/dot{path}"
            return client.request(method, full_path, json=json, params=params, timeout=timeout)
    except HubError as e:
        raise click.ClickException(str(e)) from e


def _rows(ctx: click.Context, data: Any, columns: List[str]) -> None:
    if cli_main.as_json(ctx):
        emit(data, True)
        return
    rows = [{column: truncate(item.get(column, "")) for column in columns} for item in data or []]
    print_rows(rows, columns)


@click.group()
def dot() -> None:
    """Dot: persistent personal agent memory, focus, patrol, and delegation."""


@dot.command("setup")
@click.option(
    "--env-preset",
    default=None,
    help="Provider env preset for Dot's Chat tab (default: the Claude default preset).",
)
@click.pass_context
def dot_setup(ctx: click.Context, env_preset: Optional[str]) -> None:
    """Create Dot's memory home, Chat tab and schedules (safe to repeat)."""
    settings = ctx.obj
    preset = (
        env_preset
        or settings.env_preset_for_agent_type("claude")
        or getattr(settings, "default_env_preset", None)
    )
    emit(_call(ctx, "POST", "/setup", json={"env_preset": preset}), cli_main.as_json(ctx))


@dot.command("status")
@click.pass_context
def dot_status(ctx: click.Context) -> None:
    """Show Dot's tab, session and memory counts."""
    emit(_call(ctx, "GET", "/status"), cli_main.as_json(ctx))


@dot.command("health")
@click.pass_context
def dot_health(ctx: click.Context) -> None:
    """Run deterministic memory health checks."""
    data = _call(ctx, "GET", "/health")
    if cli_main.as_json(ctx):
        emit(data, True)
        return
    for check in data.get("checks", []):
        mark = "ok  " if check.get("ok") else "WARN"
        click.echo(f"{mark} {check.get('name')}: {check.get('detail')}")


@dot.command("patrol")
@click.option(
    "--enable/--disable",
    "enabled",
    default=None,
    help="Turn Dot's daily demand digest on or off.",
)
@click.option(
    "--daily/--no-daily",
    "daily_enabled",
    default=None,
    help="Enable or disable daily InfoWall & MR status digest.",
)
@click.option("--daily-slot", multiple=True, help="Replace daily slots (HH:MM); repeat for each.")
@click.option("--workspace-id", default=None, help="Bind demand radar workspace id.")
@click.option(
    "--realtime/--no-realtime",
    "realtime_enabled",
    default=None,
    help="Enable or disable Feishu WebSocket event dispatch independently of patrol.",
)
@click.option("--run", "run_now", is_flag=True, help="Run the demand digest immediately.")
@click.option(
    "--channel",
    type=click.Choice(["all", "daily"]),
    default="all",
    show_default=True,
    help="Channel for --run.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="With --run, preview deterministic findings without model or notification writes.",
)
@click.option(
    "--notify/--no-notify",
    default=True,
    show_default=True,
    help="With --run, control Feishu notification delivery.",
)
@click.pass_context
def dot_patrol(
    ctx: click.Context,
    enabled: Optional[bool],
    daily_enabled: Optional[bool],
    daily_slot: Tuple[str, ...],
    workspace_id: Optional[str],
    realtime_enabled: Optional[bool],
    run_now: bool,
    channel: str,
    dry_run: bool,
    notify: bool,
) -> None:
    """Show, configure, or run Dot's demand radar and realtime Feishu events."""
    changes: Dict[str, Any] = {}
    for name, value in (
        ("enabled", enabled),
        ("realtime_enabled", realtime_enabled),
        ("daily_enabled", daily_enabled),
        ("workspace_id", workspace_id),
    ):
        if value is not None:
            changes[name] = value
    if daily_slot:
        changes["daily_slots"] = list(daily_slot)

    if run_now:
        if changes:
            raise click.UsageError("Pass --run separately from patrol configuration options.")
        data = _call(
            ctx,
            "POST",
            "/api/patrol/run",
            json={"channel": channel, "dry_run": dry_run, "notify": notify},
            timeout=12500.0,
        )
        emit(data, cli_main.as_json(ctx))
        return

    if realtime_enabled is not None and len(changes) > 1:
        raise click.UsageError(
            "Use --realtime/--no-realtime separately from scheduled patrol options."
        )
    if changes:
        data = _call(ctx, "PATCH", "/patrol", json=changes)
    else:
        data = _call(ctx, "GET", "/patrol")
    if cli_main.as_json(ctx):
        emit(data, True)
        return
    realtime = data.get("realtime")
    cfg = data.get("config", data)
    master = "on" if cfg.get("enabled") else "off"
    daily_flag = "on" if cfg.get("daily_enabled") else "off"
    slots = ", ".join(cfg.get("daily_slots") or []) or "none"
    click.echo(f"patrol: {master} (daily={daily_flag} at {slots})")

    if realtime is not None:
        enabled_label = "on" if realtime["effective_enabled"] else "off"
        connected = "yes" if realtime["frontier_connected"] else "no"
        ready = "yes" if realtime["realtime_stream_healthy"] else "no"
        session = "yes" if realtime["has_web_session"] else "no"
        override = realtime["env_override"]
        override_label = "" if override is None else f"; env_override={enabled_label}"
        click.echo(
            f"Feishu WebSocket: realtime={enabled_label}; connected={connected}; "
            f"replay_ready={ready}; web_session={session}{override_label}"
        )


@dot.command("identity")
@click.option("--name", default=None, help="Dot's new name (1-40 characters).")
@click.option("--avatar", default=None, help="Short emoji or text; '' clears it.")
@click.option("--avatar-image", default=None, help="PNG, JPEG, GIF or WebP file (max 2 MB).")
@click.option("--clear-image", is_flag=True, help="Remove the avatar image.")
@click.pass_context
def dot_identity(
    ctx: click.Context,
    name: Optional[str],
    avatar: Optional[str],
    avatar_image: Optional[str],
    clear_image: bool,
) -> None:
    """Show or change Dot's name and avatar."""
    data = None
    if avatar_image:
        file_path = Path(avatar_image).expanduser()
        try:
            encoded = base64.b64encode(file_path.read_bytes()).decode("ascii")
        except OSError as exc:
            raise click.ClickException(f"Cannot read {avatar_image}: {exc}") from None
        data = _call(ctx, "POST", "/identity/avatar", json={"data_base64": encoded})
    elif clear_image:
        data = _call(ctx, "DELETE", "/identity/avatar")
    if name is not None or avatar is not None:
        data = _call(ctx, "PATCH", "/identity", json={"name": name, "avatar": avatar})
    emit(
        data if data is not None else _call(ctx, "GET", "/identity"),
        cli_main.as_json(ctx),
    )


@dot.command("rotate")
@click.pass_context
def dot_rotate(ctx: click.Context) -> None:
    """Start a fresh Dot session on the next turn."""
    emit(_call(ctx, "POST", "/rotate"), cli_main.as_json(ctx))


@dot.command("notify")
@click.argument("text", default="")
@click.option(
    "--question-ref",
    default=None,
    help="Mirror an existing live question in the Dot Chat.",
)
@click.option("--title", default=None, help="Card title; without it a plain message is sent.")
@click.option(
    "--tone",
    type=click.Choice(["done", "failed", "decision", "info"]),
    default="info",
    show_default=True,
    help="Card colour: done green, failed red, decision orange, info blue.",
)
@click.pass_context
def dot_notify(
    ctx: click.Context,
    text: str,
    title: Optional[str],
    tone: str,
    question_ref: Optional[str],
) -> None:
    """Send a short message to the user's Feishu chat (the bot bound to the Dot Chat)."""
    body: dict[str, Any] = {"text": text, "tone": tone}
    if question_ref:
        body["question_ref"] = question_ref
    if title:
        body["title"] = title
    emit(_call(ctx, "POST", "/notify", json=body), cli_main.as_json(ctx))


# ── scouting ────────────────────────────────────────────────────────────


@dot.command("scout")
@click.option("--run", "run_funnel", is_flag=True, help="Run the two-stage scout funnel.")
@click.option(
    "--dry-run/--no-dry-run",
    default=True,
    show_default=True,
    help="With --run, dry-run never sends a Feishu notice; --no-dry-run allows Speak-Bar pushes.",
)
@click.pass_context
def dot_scout(ctx: click.Context, run_funnel: bool, dry_run: bool) -> None:
    """Show the interest radar profile, or run the scout funnel with --run."""
    if run_funnel:
        emit(
            _call(ctx, "POST", "/scout/run", json={"dry_run": dry_run}),
            cli_main.as_json(ctx),
        )
    else:
        emit(_call(ctx, "GET", "/scout/profile"), cli_main.as_json(ctx))


# ── memory ──────────────────────────────────────────────────────────────


@dot.command("cards")
@click.argument("query", required=False, default=None)
@click.option("--kind", type=click.Choice(CARD_KINDS), default=None)
@click.option("--limit", type=int, default=8, show_default=True, help="Limit when QUERY is set.")
@click.option("--archived", is_flag=True, help="Include archived cards.")
@click.pass_context
def dot_cards(
    ctx: click.Context,
    query: Optional[str],
    kind: Optional[str],
    limit: int,
    archived: bool,
) -> None:
    """List memory cards (newest first), or search them when QUERY is given."""
    params: Dict[str, Any] = {"include_archived": archived}
    if kind:
        params["kind"] = kind
    if query:
        params["q"] = query
        params["limit"] = limit
        _rows(
            ctx,
            _call(ctx, "GET", "/recall", params=params),
            ["id", "kind", "title", "summary"],
        )
        return
    _rows(
        ctx,
        _call(ctx, "GET", "/cards", params=params),
        ["id", "kind", "importance", "title", "summary"],
    )


@dot.command("show")
@click.argument("card_id")
@click.pass_context
def dot_show(ctx: click.Context, card_id: str) -> None:
    """Print one card in full."""
    card = _call(ctx, "GET", f"/cards/{quote(card_id, safe='')}")
    if cli_main.as_json(ctx):
        emit(card, True)
        return
    click.echo(
        f"{card['title']}  [{card['id']} · {card['kind']} · importance {card['importance']}]"
    )
    if card.get("summary"):
        click.echo(f"summary: {card['summary']}")
    for key in ("tags", "links", "files"):
        if card.get(key):
            click.echo(f"{key}: {', '.join(card[key])}")
    if card.get("source"):
        click.echo(f"source: {card['source']}")
    if card.get("body"):
        click.echo("")
        click.echo(card["body"])


def _upload(ctx: click.Context, path: str) -> str:
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        raise click.ClickException(f"Not a file: {path}")
    try:
        data = base64.b64encode(file_path.read_bytes()).decode("ascii")
    except OSError as exc:
        raise click.ClickException(f"Cannot read {path}: {exc.strerror or exc}") from exc
    result = _call(ctx, "POST", "/files", json={"filename": file_path.name, "data_base64": data})
    return str(result["path"])


@dot.command("remember")
@click.option("--id", "card_id", default=None, help="Update this card instead of creating one.")
@click.option("--kind", type=click.Choice(CARD_KINDS), default=None, help="Default: knowledge.")
@click.option("--title", default=None)
@click.option("--summary", default=None, help="One line. Shown in context packs.")
@click.option("--body", default=None, help="Full text. Use '-' to read stdin.")
@click.option("--tag", "tags", multiple=True)
@click.option("--importance", type=click.IntRange(1, 5), default=None)
@click.option("--link", "links", multiple=True, help="Related card id (repeatable).")
@click.option(
    "--file",
    "files",
    multiple=True,
    help="Local file to store with the card (repeatable).",
)
@click.option("--source", default=None, help="Where this came from (URL, task id, ...).")
@click.option(
    "--scope",
    default=None,
    help="Card scope: 'always', 'contextual' (default), or 'workspace:<id>'.",
)
@click.option(
    "--share-with-workers/--dot-only",
    "shared_with_workers",
    default=None,
    help="Share this card with workspace workers and reviewers.",
)
@click.option(
    "--supersedes",
    default=None,
    help="Existing card id to mark archived and superseded by this card.",
)
@click.pass_context
def dot_remember(
    ctx: click.Context,
    card_id: Optional[str],
    kind: Optional[str],
    title: Optional[str],
    summary: Optional[str],
    body: Optional[str],
    tags: Tuple[str, ...],
    importance: Optional[int],
    links: Tuple[str, ...],
    files: Tuple[str, ...],
    source: Optional[str],
    scope: Optional[str],
    shared_with_workers: Optional[bool],
    supersedes: Optional[str],
) -> None:
    """Save a memory card (or update one with --id; unset fields are kept)."""
    if body == "-":
        body = click.get_text_stream("stdin").read()
    card: Dict[str, Any] = {}
    if card_id is not None and not card_id.strip():
        raise click.ClickException("--id is empty; leave it out to create a new card")
    if card_id:
        card = _call(ctx, "GET", f"/cards/{quote(card_id, safe='')}")
        card = {
            key: card.get(key)
            for key in (
                "id",
                "kind",
                "title",
                "summary",
                "body",
                "tags",
                "importance",
                "links",
                "files",
                "source",
                "scope",
                "shared_with_workers",
            )
            if card.get(key) is not None
        }
    elif not title:
        raise click.ClickException("--title is required for a new card.")
    stored = [_upload(ctx, path) for path in files]
    updates: Dict[str, Any] = {
        "kind": kind,
        "title": title,
        "summary": summary,
        "body": body,
        "importance": importance,
        "source": source,
        "scope": scope,
        "shared_with_workers": shared_with_workers,
        "supersedes": supersedes,
    }
    card.update({key: value for key, value in updates.items() if value is not None})
    card.setdefault("kind", "knowledge")
    if tags:
        card["tags"] = sorted(set(card.get("tags") or []) | set(tags))
    if links:
        card["links"] = list(dict.fromkeys([*(card.get("links") or []), *links]))
    if stored:
        card["files"] = list(dict.fromkeys([*(card.get("files") or []), *stored]))
    saved = _call(ctx, "POST", "/cards", json=card)
    if cli_main.as_json(ctx):
        emit(saved, True)
    else:
        click.echo(f"saved {saved['id']} ({saved['kind']}): {saved['title']}")
        for sim in saved.get("similar_cards") or []:
            click.echo(
                f"  similar card [{sim.get('id')}] ({sim.get('kind')}): {sim.get('title')} "
                "— consider `--supersedes <id>` if replacing."
            )


@dot.command("forget")
@click.argument("card_id")
@click.option("--hard", is_flag=True, help="Delete the file instead of archiving it.")
@click.pass_context
def dot_forget(ctx: click.Context, card_id: str, hard: bool) -> None:
    """Archive (or delete) a memory card. Git history keeps old versions."""
    data = _call(ctx, "DELETE", f"/cards/{quote(card_id, safe='')}", params={"hard": hard})
    emit(data, cli_main.as_json(ctx))


def _slice_journal_tail_entries(text: str, tail_entries: int) -> Tuple[str, int, int]:
    """Return ``(sliced_text, returned_count, total_count)`` for the last N entries."""
    if not text or not text.strip():
        return "", 0, 0
    matches = list(_JOURNAL_ENTRY_HEADER_RE.finditer(text))
    if matches:
        starts = [m.start() for m in matches]
        starts.append(len(text))
        entries = [text[starts[i] : starts[i + 1]].strip() for i in range(len(matches))]
        selected = entries[-tail_entries:]
        return "\n\n".join(selected), len(selected), len(entries)
    blocks = [part.strip() for part in re.split(r"\n{2,}", text.strip()) if part.strip()]
    selected = blocks[-tail_entries:]
    return "\n\n".join(selected), len(selected), len(blocks)


@dot.command("journal")
@click.option("--day", default=None, help="YYYY-MM-DD (default: latest).")
@click.option(
    "--tail-entries",
    type=click.IntRange(min=1),
    default=None,
    help="Only display the last N journal entries instead of the entire day file.",
)
@click.pass_context
def dot_journal(ctx: click.Context, day: Optional[str], tail_entries: Optional[int]) -> None:
    """Print one day of the raw talk log (optionally sliced with --tail-entries)."""
    data = _call(ctx, "GET", "/journal", params={"day": day} if day else None)
    raw_text = (data.get("text") or "") if isinstance(data, dict) else ""
    if tail_entries is not None:
        sliced_text, returned_count, total_count = _slice_journal_tail_entries(
            raw_text, tail_entries
        )
        if cli_main.as_json(ctx):
            payload = dict(data) if isinstance(data, dict) else {"text": raw_text}
            payload["text"] = sliced_text
            payload["tail_entries"] = tail_entries
            payload["returned_entries"] = returned_count
            payload["total_entries"] = total_count
            emit(payload, True)
            return
        if not sliced_text:
            click.echo("(empty)")
            return
        chosen_day = data.get("day") if isinstance(data, dict) else None
        day_label = f" for {chosen_day}" if chosen_day else ""
        if total_count > returned_count:
            header = f"[showing last {returned_count} of {total_count} entries{day_label}]\n\n"
            echo_text(header + sliced_text)
        else:
            echo_text(sliced_text)
        return
    if cli_main.as_json(ctx):
        emit(data, True)
        return
    echo_text(raw_text or "(empty)")


# ── focus ───────────────────────────────────────────────────────────────


@dot.group("focus")
def dot_focus() -> None:
    """Dot's short list of what matters now (at most 7)."""


FOCUS_COLUMNS = ["id", "priority", "status", "title", "why"]


@dot_focus.command("list")
@click.option("--all", "include_all", is_flag=True, help="Include done and dropped items.")
@click.pass_context
def dot_focus_list(ctx: click.Context, include_all: bool) -> None:
    _rows(ctx, _call(ctx, "GET", "/focus", params={"all": include_all}), FOCUS_COLUMNS)


def _parse_focus_steps_arg(steps: Tuple[str, ...]) -> Optional[List[Dict[str, str]]]:
    if not steps:
        return None
    parsed: List[Dict[str, str]] = []
    for raw in steps:
        part = raw.strip()
        if not part:
            continue
        if ":" in part:
            prefix, rest = part.split(":", 1)
            if prefix.strip() in ("done", "active", "todo") and rest.strip():
                parsed.append({"status": prefix.strip(), "label": rest.strip()})
                continue
        parsed.append({"status": "todo", "label": part})
    return parsed


@dot_focus.command("add")
@click.argument("title")
@click.option("--why", default="")
@click.option("--priority", type=click.IntRange(1, 5), default=3, show_default=True)
@click.option(
    "--step",
    "steps",
    multiple=True,
    help="Step item ('done:label', 'active:label', or 'todo:label'; repeatable).",
)
@click.option(
    "--waiting-on",
    type=click.Choice(["user", "agent"]),
    default=None,
    help="Who this Focus item is waiting on.",
)
@click.pass_context
def dot_focus_add(
    ctx: click.Context,
    title: str,
    why: str,
    priority: int,
    steps: Tuple[str, ...],
    waiting_on: Optional[str],
) -> None:
    body: Dict[str, Any] = {"title": title, "why": why, "priority": priority}
    parsed_steps = _parse_focus_steps_arg(steps)
    if parsed_steps is not None:
        body["steps"] = parsed_steps
    if waiting_on is not None:
        body["waiting_on"] = waiting_on
    item = _call(ctx, "POST", "/focus", json=body)
    emit(item, cli_main.as_json(ctx))


def _set_focus(ctx: click.Context, focus_id: str, **changes: Any) -> None:
    body = {key: value for key, value in changes.items() if value is not None}
    item = _call(ctx, "PATCH", f"/focus/{quote(focus_id, safe='')}", json=body)
    emit(item, cli_main.as_json(ctx))


@dot_focus.command("update")
@click.argument("focus_id")
@click.option("--title", default=None)
@click.option("--why", default=None)
@click.option("--priority", type=click.IntRange(1, 5), default=None)
@click.option(
    "--step",
    "steps",
    multiple=True,
    help="Replace steps ('done:label', 'active:label', or 'todo:label'; repeatable).",
)
@click.option(
    "--waiting-on",
    type=click.Choice(["user", "agent", "none"]),
    default=None,
    help="Who this Focus item is waiting on ('none' clears).",
)
@click.pass_context
def dot_focus_update(
    ctx: click.Context,
    focus_id: str,
    title: Optional[str],
    why: Optional[str],
    priority: Optional[int],
    steps: Tuple[str, ...],
    waiting_on: Optional[str],
) -> None:
    parsed_steps = _parse_focus_steps_arg(steps)
    resolved_waiting: Optional[str] = None
    if waiting_on is not None:
        resolved_waiting = "" if waiting_on == "none" else waiting_on
    _set_focus(
        ctx,
        focus_id,
        title=title,
        why=why,
        priority=priority,
        steps=parsed_steps,
        waiting_on=resolved_waiting,
    )


@dot_focus.command("done")
@click.argument("focus_id")
@click.pass_context
def dot_focus_done(ctx: click.Context, focus_id: str) -> None:
    _set_focus(ctx, focus_id, status="done")


@dot_focus.command("drop")
@click.argument("focus_id")
@click.pass_context
def dot_focus_drop(ctx: click.Context, focus_id: str) -> None:
    _set_focus(ctx, focus_id, status="dropped")


# ── work ────────────────────────────────────────────────────────────────


@dot.group("work")
def dot_work() -> None:
    """Hub Tasks that Dot delegated or watches."""


@dot_work.command("list")
@click.option("--all", "include_all", is_flag=True, help="Include closed items.")
@click.pass_context
def dot_work_list(ctx: click.Context, include_all: bool) -> None:
    _rows(
        ctx,
        _call(ctx, "GET", "/work", params={"all": include_all}),
        ["task_id", "status", "workspace_id", "title", "result_card"],
    )


@dot.command("watch")
@click.argument("task_id")
@click.option(
    "--stall-hours",
    type=click.FloatRange(min=0, min_open=True, max=720),
    default=None,
    help="Alert Dot when the task shows no progress this long (default: 2).",
)
@click.pass_context
def dot_watch(ctx: click.Context, task_id: str, stall_hours: Optional[float]) -> None:
    """Watch an existing Hub Task: Dot is woken when it ends, needs input, or stalls."""
    item = _call(
        ctx,
        "POST",
        f"/work/{quote(task_id, safe='')}/watch",
        json={"stall_hours": stall_hours},
    )
    if cli_main.as_json(ctx):
        emit(item, True)
    else:
        click.echo(f"watching {item['task_id']} ({item.get('status')}): {item.get('title')}")


@dot.command("unwatch")
@click.argument("task_id")
@click.pass_context
def dot_unwatch(ctx: click.Context, task_id: str) -> None:
    """Stop tracking a Hub Task."""
    item = _call(ctx, "POST", f"/work/{quote(task_id, safe='')}/unwatch")
    if cli_main.as_json(ctx):
        emit(item, True)
    else:
        click.echo(f"stopped watching {item['task_id']}")


@dot.command("delegate")
@click.option(
    "--workspace",
    "workspace_id",
    default=None,
    help="Workspace id (defaults to unambiguous cwd match).",
)
@click.option("--title", required=True)
@click.option("--goal", required=True, help="What outcome is wanted, and why.")
@click.option(
    "--done-when",
    "done_when",
    multiple=True,
    required=True,
    help="One check a stranger can verify (repeat for each check).",
)
@click.option("--output", default="", help="What the result is and where it goes.")
@click.option("--context", default="", help="Facts, paths and links the worker needs.")
@click.option("--out-of-scope", default="", help="What the worker must not do or change.")
@click.option("--constraints", default="", help="Limits: style, tools, budget.")
@click.option("--agent", "agent_type", type=click.Choice(AGENT_TYPES), default=None)
@click.option("--mode", "task_mode", type=click.Choice(TASK_MODES), default=None)
@click.option(
    "--model",
    default=None,
    help="Explicit provider model ID for the isolated Chat session.",
)
@click.option("--effort", default=None, help="Reasoning effort level.")
@click.option(
    "--fast/--no-fast",
    "fast",
    default=None,
    help="Enable or disable Fast mode when supported by the selected model.",
)
@click.option("--env-preset", "env_preset", default=None, help="Provider env preset name or id.")
@click.option(
    "--recipe",
    type=click.Choice(RECIPES),
    default=None,
    help="Standardized pipeline recipe.",
)
@click.option("--demand-id", "demand_id", default=None, help="Linked InfoWall demand ID.")
@click.option("--no-start", is_flag=True, help="Register only; do not dispatch.")
@click.option("--request-key", default=None, help="Idempotency key for safe retries.")
@click.option(
    "--stall-hours",
    type=click.FloatRange(min=0, min_open=True, max=720),
    default=None,
    help="Alert Dot when the task shows no progress this long (default: 2).",
)
@click.option(
    "--session",
    "session_id",
    default=None,
    help="Run in an explicit existing agent session.",
)
@click.option(
    "--readonly/--writable",
    "readonly",
    default=False,
    help="Read-only investigation: no edits or worktree; triage-style subagent mode.",
)
@click.option(
    "--auto-accept/--require-acceptance",
    "auto_accept_on_pass",
    default=None,
    help="Override blind-review pass auto-acceptance policy for the delegated task.",
)
@click.option(
    "--why",
    default="",
    help="One line: why this model/directory/mode was chosen (shown on the receipt).",
)
@click.option("--confirm", is_flag=True, help="Send even if the brief check warns.")
@click.pass_context
def dot_delegate(
    ctx: click.Context,
    workspace_id: Optional[str],
    title: str,
    goal: str,
    done_when: Tuple[str, ...],
    output: str,
    context: str,
    out_of_scope: str,
    constraints: str,
    agent_type: Optional[str],
    task_mode: Optional[str],
    model: Optional[str],
    effort: Optional[str],
    fast: Optional[bool],
    env_preset: Optional[str],
    recipe: Optional[str],
    demand_id: Optional[str],
    no_start: bool,
    request_key: Optional[str],
    stall_hours: Optional[float],
    session_id: Optional[str],
    readonly: bool,
    auto_accept_on_pass: Optional[bool],
    why: str,
    confirm: bool,
) -> None:
    """Hand a job to a Hub Task with a full brief. Dot is woken when it ends."""
    try:
        with cli_main.get_client(ctx) as client:
            resolved_ws = resolve_workspace_id(client, workspace_id)
            body: Dict[str, Any] = {
                "workspace_id": resolved_ws,
                "title": title,
                "goal": goal,
                "done_when": list(done_when),
                "output": output,
                "context": context,
                "out_of_scope": out_of_scope,
                "constraints": constraints,
                "readonly": readonly,
                "why": why,
                "start": not no_start,
                "confirm": confirm,
            }
            if agent_type:
                body["agent_type"] = agent_type
            if task_mode:
                body["task_mode"] = task_mode
            if model:
                body["model"] = model
            if effort:
                body["effort"] = effort
            if fast is not None:
                body["fast"] = fast
            if env_preset:
                body["env_preset"] = env_preset
            if recipe:
                body["recipe"] = recipe
            if demand_id:
                body["demand_id"] = demand_id
            if request_key:
                body["request_key"] = request_key
            if stall_hours is not None:
                body["stall_hours"] = stall_hours
            if session_id:
                body["session_id"] = session_id
            if auto_accept_on_pass is not None:
                body["auto_accept_on_pass"] = auto_accept_on_pass
            result = client.request("POST", "/api/dot/delegate", json=body)
    except HubError as e:
        raise click.ClickException(str(e)) from e

    if cli_main.as_json(ctx):
        emit(result, True)
    else:
        if result.get("held"):
            click.echo("Not sent: the brief check held this task.")
        for warning in result.get("warnings") or []:
            click.echo(f"- {warning}")
        if result.get("held"):
            click.echo("Fix the brief and send again, or add --confirm if these do not apply.")
        else:
            item = result.get("work") or {}
            click.echo(
                f"delegated {item.get('task_id')} ({item.get('status')}): {item.get('title')}"
            )
            if result.get("receipt_summary"):
                click.echo(result["receipt_summary"])
    if result.get("held"):
        ctx.exit(1)


@dot.command("review")
@click.argument("task_id")
@click.option(
    "--verdict",
    type=click.Choice(["ok", "redo", "skip"]),
    required=True,
    help="skip: you cannot judge it (say why in --note); it is not counted.",
)
@click.option(
    "--cause",
    type=click.Choice(["brief", "env", "worker", "change"]),
    default=None,
    help="Why it missed (required for redo): the brief, the environment, the worker, "
    "or the user changed what they want.",
)
@click.option(
    "--note",
    default="",
    help="One line on what you saw. Required for skip and for a redo not caused by the brief.",
)
@click.option(
    "--lesson",
    default="",
    help='New rule for future briefs (cause brief): "When <situation>, <what to put in the brief>".',
)
@click.option("--lesson-id", default=None, help="Vote for an existing lesson instead.")
@click.pass_context
def dot_review(
    ctx: click.Context,
    task_id: str,
    verdict: str,
    cause: Optional[str],
    note: str,
    lesson: str,
    lesson_id: Optional[str],
) -> None:
    """Judge a task Dot delegated, once it came back."""
    body: Dict[str, Any] = {
        "verdict": verdict,
        "cause": cause,
        "note": note,
        "lesson": lesson,
    }
    if lesson_id:
        body["lesson_id"] = lesson_id
    result = _call(ctx, "POST", f"/work/{quote(task_id, safe='')}/review", json=body)
    if cli_main.as_json(ctx):
        emit(result, True)
        return
    click.echo(f"reviewed {task_id}: {verdict}" + (f" ({cause})" if cause else ""))
    saved = result.get("lesson")
    if saved:
        if result.get("lesson_reused"):
            click.echo("an existing lesson says the same; voted for it instead")
        click.echo(f"lesson [{saved['id']}] x{saved.get('votes')}: {saved.get('rule')}")


# ── lessons ─────────────────────────────────────────────────────────────


@dot.group("lessons", invoke_without_command=True)
@click.option("--all", "include_all", is_flag=True, help="Include dropped and merged lessons.")
@click.pass_context
def dot_lessons(ctx: click.Context, include_all: bool) -> None:
    """Rules for briefs, learned from tasks that came back wrong."""
    if ctx.invoked_subcommand is not None:
        return
    data = _call(ctx, "GET", "/lessons", params={"all": include_all})
    if cli_main.as_json(ctx):
        emit(data, True)
        return
    stats = data.get("stats") or {}
    if stats.get("returned"):
        causes = ", ".join(
            f"{cause} {count}" for cause, count in (stats.get("causes") or {}).items()
        )
        click.echo(
            f"first pass: {stats.get('first_pass', 0)}/{stats.get('reviewed', 0)} of the latest "
            f"reviews" + (f" (misses: {causes})" if causes else "") + "; "
            f"judged {stats.get('judged', 0)}/{stats['returned']} returned tasks, "
            f"{stats.get('pending', 0)} waiting for review"
        )
        if stats.get("confirmed"):
            click.echo(
                f"sent past brief warnings: first pass "
                f"{stats.get('confirmed_first_pass', 0)}/{stats['confirmed']}"
            )
    rows = [
        {
            "id": lesson.get("id"),
            "votes": lesson.get("votes"),
            "score": lesson.get("score"),
            "shown": lesson.get("reach") or ("always" if lesson.get("in_session") else "hidden"),
            "rule": truncate(lesson.get("rule", "")),
        }
        for lesson in data.get("lessons") or []
    ]
    print_rows(rows, ["id", "votes", "score", "shown", "rule"])


@dot_lessons.command("add")
@click.argument("rule")
@click.pass_context
def dot_lessons_add(ctx: click.Context, rule: str) -> None:
    """Add a rule for briefs by hand."""
    emit(_call(ctx, "POST", "/lessons", json={"rule": rule}), cli_main.as_json(ctx))


@dot_lessons.command("edit")
@click.argument("lesson_id")
@click.argument("rule")
@click.pass_context
def dot_lessons_edit(ctx: click.Context, lesson_id: str, rule: str) -> None:
    """Reword a lesson (votes are kept)."""
    path = f"/lessons/{quote(lesson_id, safe='')}"
    emit(_call(ctx, "PATCH", path, json={"rule": rule}), cli_main.as_json(ctx))


@dot_lessons.command("drop")
@click.argument("lesson_id")
@click.pass_context
def dot_lessons_drop(ctx: click.Context, lesson_id: str) -> None:
    """Drop a lesson that was wrong or no longer applies."""
    emit(
        _call(ctx, "DELETE", f"/lessons/{quote(lesson_id, safe='')}"),
        cli_main.as_json(ctx),
    )


@dot_lessons.command("merge")
@click.argument("keep_id")
@click.argument("other_ids", nargs=-1, required=True)
@click.pass_context
def dot_lessons_merge(ctx: click.Context, keep_id: str, other_ids: Tuple[str, ...]) -> None:
    """Fold lessons that say the same thing into KEEP_ID (strength and votes add up)."""
    body = {"keep": keep_id, "others": list(other_ids)}
    emit(_call(ctx, "POST", "/lessons/merge", json=body), cli_main.as_json(ctx))


# ── inbox ───────────────────────────────────────────────────────────────


@dot.group("inbox", invoke_without_command=True)
@click.option("--all", "include_all", is_flag=True, help="Include read events.")
@click.pass_context
def dot_inbox(ctx: click.Context, include_all: bool) -> None:
    """Task events for Dot (shown once in its next turn)."""
    if ctx.invoked_subcommand is None:
        _rows(
            ctx,
            _call(ctx, "GET", "/inbox", params={"all": include_all}),
            ["id", "at", "kind", "read", "text"],
        )


@dot_inbox.command("ack")
@click.argument("event_ids", nargs=-1)
@click.pass_context
def dot_inbox_ack(ctx: click.Context, event_ids: Tuple[str, ...]) -> None:
    """Mark events read (all unread when no ids are given)."""
    body = {"ids": list(event_ids)} if event_ids else {}
    emit(_call(ctx, "POST", "/inbox/ack", json=body), cli_main.as_json(ctx))
