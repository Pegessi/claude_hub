"""Build Dot's context packs and worker/reviewer preference blocks.

Two packs keep Dot's mind small and fresh:

* the **session pack** (role, tool guide, delegation rules, brief lessons, and
  standing `scope="always"` cards) is passed as the system prompt and stays
  fixed for one provider session;
* the **turn pack** (time, focus, open work, pending obligations, new events,
  recalled cards and, on a session's first turn, the recent talk) is rebuilt
  for every turn. Consecutive turns within the same session emit an incremental
  diff against the previous turn's injected snapshot (`+` added, `~` changed,
  `-` removed, or a single-line unchanged summary marker), automatically
  resetting to a full baseline on the first turn, after rotation, or when too
  much time or too many turns have elapsed since the last baseline.

Both have hard size caps so memory growth never floods the conversation.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from ..agent_stream.redaction import mask_secrets
from .events_gateway import EXTERNAL_EVENT, render_external_event, triggers_wake
from .index import DotIndex, is_episodic_card, recallable
from .lessons import session_rules
from .prompts import DOT_CONTEXT_HEADER, TOOL_GUIDE, TURN_RULES
from .storage.store import DotStore
from .store import DEFAULT_NAME, Card, resolve_dot_home, utc_now

logger = logging.getLogger(__name__)

SESSION_PACK_CHARS = 12000
SESSION_PACK_MAX_BYTES = 12000
TURN_PACK_CHARS = 5000
TURN_PACK_MAX_BYTES = 5500
TURN_PACK_DIFF_MAX_AGE = timedelta(minutes=30)
TURN_PACK_DIFF_MAX_TURNS = 12
_LESSONS_CHARS = 1800
_ALWAYS_CARDS_CHARS = 1800
_RECALL_CHARS = 1200
# Focus and work come first; caps keep room for events and recalled memory behind them.
_FOCUS_CHARS = 1600
_WORK_CHARS = 1400
_OBLIGATIONS_CHARS = 800
_ATTENTION_CHARS = 1200
_LINE_CHARS = 240
_WORKER_ALWAYS_CHARS = 1200
_WORKER_CONTEXTUAL_CHARS = 600
_WORKER_PREF_TOTAL_CHARS = 1800
_WORKER_PREF_MAX_BYTES = 1900
_SNAPSHOT_OMITTED = object()


def _clip(text: str, limit: int = _LINE_CHARS) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fingerprint_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _make_item(item_id: str, body: str) -> dict[str, str]:
    return {
        "id": item_id,
        "body": body,
        "hash": _fingerprint_text(body),
    }


def _fingerprint_items(items: Sequence[dict[str, str]]) -> str:
    payload = "\n".join(f"{item.get('id', '')}:{item.get('hash', '')}" for item in items)
    return _fingerprint_text(payload)


def _parse_iso_moment(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _card_line(card: Card) -> str:
    detail = card.summary or card.body
    summary = f" — {_clip(detail)}" if detail else ""
    return f"- [{_clip(card.id, 120)}] {_clip(card.title, 120)}{summary}"


def _take_lines(
    lines: Iterable[str],
    budget: int,
    *,
    newest_last: bool = False,
    byte_budget: Optional[int] = None,
) -> list[str]:
    """Lines from the front that fit ``budget`` (and optional UTF-8 ``byte_budget``); from the back when the newest are last."""
    ordered = list(lines)
    taken: list[str] = []
    used = 0
    used_bytes = 0
    for line in reversed(ordered) if newest_last else ordered:
        line_bytes = len(line.encode("utf-8"))
        if used + len(line) + 1 > budget:
            break
        if byte_budget is not None and used_bytes + line_bytes + 1 > byte_budget:
            break
        taken.append(line)
        used += len(line) + 1
        used_bytes += line_bytes + 1
    return taken[::-1] if newest_last else taken


def _take_items(
    items: Sequence[dict[str, str]],
    budget: int,
    *,
    newest_last: bool = False,
) -> list[dict[str, str]]:
    """Items whose baseline ``- {body}`` line fits ``budget``."""
    ordered = list(items)
    taken: list[dict[str, str]] = []
    used = 0
    for item in reversed(ordered) if newest_last else ordered:
        line_len = len(item.get("body", "")) + 2
        if used + line_len + 1 > budget:
            break
        taken.append(item)
        used += line_len + 1
    return taken[::-1] if newest_last else taken


def _ranked(cards: list[Card]) -> list[Card]:
    newest_first = sorted(cards, key=lambda card: card.updated, reverse=True)
    return sorted(newest_first, key=lambda card: -card.importance)


def _coerce_store(store: DotStore | Path | str) -> DotStore:
    return store if isinstance(store, DotStore) else DotStore(Path(store))


def _assemble_session_pack(
    store_or_home: DotStore | Path | str,
) -> tuple[str, list[str]]:
    """Assemble the session pack by whole lines and record any sections that were cut."""
    store = _coerce_store(store_or_home)
    budget = SESSION_PACK_CHARS
    byte_budget = SESSION_PACK_MAX_BYTES
    parts: list[str] = []
    cuts: list[str] = []

    preamble_blocks: list[tuple[str, str]] = [("role", store.read_role().strip())]
    name = store.read_identity()["name"]
    if name != DEFAULT_NAME:
        preamble_blocks.append(
            (
                "identity",
                f'## Your name\nThe user named you "{name}". Use this name instead of Dot.',
            )
        )
    preamble_blocks.append(("turn_rules", TURN_RULES.strip()))
    preamble_blocks.append(("tool_guide", TOOL_GUIDE.strip()))

    for section_name, raw_block in preamble_blocks:
        if not raw_block:
            continue
        lines = raw_block.splitlines()
        sep = 2 if parts else 0
        kept = _take_lines(
            lines,
            max(budget - sep, 0),
            byte_budget=max(byte_budget - sep, 0),
        )
        if len(kept) < len(lines) and section_name not in cuts:
            cuts.append(section_name)
        if not kept:
            continue
        rendered = "\n".join(kept)
        parts.append(rendered)
        budget -= sep + len(rendered)
        byte_budget -= sep + len(rendered.encode("utf-8"))

    rules = session_rules(store.list_lessons(), utc_now())
    lesson_lines = [f"- {_clip(rule.get('rule', ''))} [{rule.get('id')}]" for rule in rules]

    all_active_cards = store.list_cards()
    always_dot_cards = [
        card
        for card in _ranked(all_active_cards)
        if card.scope == "always" and not card.shared_with_workers and not is_episodic_card(card)
    ]
    always_lines = [_card_line(card) for card in always_dot_cards]

    # Health guard: if contextual user/concept cards grow large (>30), surface 'profile' in cuts
    # only for `session_pack_cuts` health diagnostics when no always-scoped cards overflowed.
    contextual_profile_cards = [
        card for card in all_active_cards if card.kind == "user" and card.scope != "always"
    ]
    if len(contextual_profile_cards) > 30 and "profile" not in cuts:
        cuts.append("profile")

    dynamic_sections = (
        (
            "lessons",
            "## Brief guidance (learned from past reviews)",
            lesson_lines,
            _LESSONS_CHARS,
        ),
        (
            "profile",
            "## Standing user & assistant preferences",
            always_lines,
            _ALWAYS_CARDS_CHARS,
        ),
    )
    for section_name, title, lines, section_cap in dynamic_sections:
        if not lines:
            continue
        sep = 2 if parts else 0
        line_budget = min(section_cap, max(budget - sep - len(title), 0))
        line_byte_budget = max(byte_budget - sep - len(title.encode("utf-8")), 0)
        kept = _take_lines(lines, line_budget, byte_budget=line_byte_budget)
        if len(kept) < len(lines) and section_name not in cuts:
            cuts.append(section_name)
        if not kept:
            continue
        block = title + "\n" + "\n".join(kept)
        parts.append(block)
        budget -= sep + len(block)
        byte_budget -= sep + len(block.encode("utf-8"))

    return "\n\n".join(parts), cuts


def build_session_pack(store: DotStore | Path | str) -> str:
    """Role + name + turn rules + tools + lessons + standing `scope='always'` cards."""
    pack, _ = _assemble_session_pack(store)
    return pack


def session_pack_cuts(store: DotStore | Path | str) -> list[str]:
    """Session pack sections with cards that did not fit (for ``health``)."""
    _, cuts = _assemble_session_pack(store)
    return cuts


@dataclass
class TurnPack:
    text: str
    delivered_event_ids: list[str] = field(default_factory=list)
    max_delivered_seq: int = 0
    is_incremental: bool = False
    snapshot: dict[str, Any] = field(default_factory=dict)


def _render_focus_steps(steps: Any) -> str:
    if not isinstance(steps, list) or not steps:
        return ""
    markers = {"done": "✓", "active": "▶", "todo": "○"}
    rendered = []
    for item in steps[:6]:
        if not isinstance(item, dict):
            continue
        label = _clip(item.get("label", ""), 48)
        status = str(item.get("status") or "todo")
        if label:
            rendered.append(f"{markers.get(status, '○')} {label}")
    return f" [{'; '.join(rendered)}]" if rendered else ""


def _focus_items(store: DotStore) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for idx, item in enumerate(store.list_focus()):
        fid = _clip(str(item.get("id") or f"focus-{idx}"), 120)
        why = f" — {_clip(item.get('why', ''), 120)}" if item.get("why") else ""
        steps = _render_focus_steps(item.get("steps"))
        waiting = item.get("waiting_on")
        wait_note = f" (waiting on {waiting})" if waiting in ("user", "agent") else ""
        body = (
            f"[{fid}] P{item.get('priority', 3)} "
            f"{_clip(item.get('title', ''), 120)}{why}{steps}{wait_note}"
        )
        items.append(_make_item(fid, body))
    return items


def _focus_lines(store: DotStore) -> list[str]:
    return [f"- {item['body']}" for item in _focus_items(store)]


def _work_items(store: DotStore) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for idx, item in enumerate(store.list_work()[-15:]):
        tid = _clip(str(item.get("task_id") or f"work-{idx}"), 120)
        state = item.get("status") or "unknown"
        where = item.get("workspace_id") or "?"
        tracking = "watched" if item.get("watched") else "delegated"
        body = (
            f"[{tid}] {_clip(item.get('title', ''), 120)} — {state} ({tracking}; workspace {where})"
        )
        items.append(_make_item(tid, body))
    return items


def _work_lines(store: DotStore) -> list[str]:
    return [f"- {item['body']}" for item in _work_items(store)]


def _memory_items(hits: Sequence[Any]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for hit in list(hits)[:6]:
        cid = _clip(str(hit.id), 120)
        snippet = f" — {_clip(hit.body or hit.summary, 220)}" if (hit.body or hit.summary) else ""
        body = f"[{cid}] ({hit.kind}) {_clip(hit.title, 120)}{snippet}"
        items.append(_make_item(cid, body))
    return items


def _obligation_items(
    store: DotStore,
    obligations: Optional[Any] = None,
) -> list[dict[str, str]]:
    """Collect pending obligations as fingerprinted TurnPack items."""
    items: list[dict[str, str]] = []
    seen_ids: set[str] = set()

    def _add(oid: str, body: str) -> None:
        clean_id = _clip(oid, 120)
        if not clean_id or clean_id in seen_ids:
            return
        seen_ids.add(clean_id)
        items.append(_make_item(clean_id, body))

    if isinstance(obligations, dict):
        for bucket, label in (
            ("awaiting_acceptance", "awaiting acceptance"),
            ("needs_input", "needs input"),
            ("failed", "failed"),
        ):
            for entry in obligations.get(bucket) or []:
                if not isinstance(entry, dict):
                    continue
                tid = str(entry.get("task_id") or entry.get("id") or "").strip()
                if not tid:
                    continue
                title = _clip(mask_secrets(str(entry.get("title", tid))), 120)
                reason = _clip(
                    mask_secrets(str(entry.get("reason") or entry.get("status") or label).strip()),
                    80,
                )
                where = _clip(mask_secrets(str(entry.get("workspace_id") or "?").strip()), 64)
                detail = label if bucket == "awaiting_acceptance" else f"{label} ({reason})"
                _add(tid, f"[{_clip(tid, 120)}] {title} — {detail} (workspace {where})")
        for entry in obligations.get("focus_waiting_on_user") or []:
            if not isinstance(entry, dict):
                continue
            action_label = str(entry.get("action_label") or "").strip()
            fid = str(
                (entry.get("action_key") if action_label else None) or entry.get("id") or ""
            ).strip()
            if not fid:
                continue
            prio = entry.get("priority", 3)
            title = _clip(mask_secrets(str(entry.get("title", fid))), 120)
            if action_label:
                step_text = _clip(mask_secrets(action_label), 100)
                _add(fid, f"[{_clip(fid, 120)}] P{prio} {title}: {step_text} — waiting on user")
            else:
                _add(fid, f"[{_clip(fid, 120)}] P{prio} {title} — waiting on user")
        return items

    if isinstance(obligations, (list, tuple)):
        for idx, entry in enumerate(obligations):
            if isinstance(entry, dict):
                oid = str(entry.get("id") or entry.get("task_id") or f"ob-{idx}").strip()
                title = _clip(entry.get("title") or entry.get("summary") or oid, 120)
                reason = str(
                    entry.get("reason") or entry.get("status") or entry.get("kind") or "pending"
                ).strip()
                _add(oid, f"[{_clip(oid, 120)}] {title} — {reason}")
            elif isinstance(entry, str) and entry.strip():
                oid = f"ob-{idx}"
                _add(oid, f"[{oid}] {_clip(entry.strip(), 160)}")
        return items

    # Derive store-scoped obligations when not explicitly supplied.
    if not store.home.exists():
        return items
    for focus in store.list_focus():
        if focus.get("waiting_on") == "user" and int(focus.get("remind_count") or 0) < 2:
            fid = str(focus.get("id") or "").strip()
            if fid:
                prio = focus.get("priority", 3)
                title = _clip(focus.get("title", fid), 120)
                _add(fid, f"[{_clip(fid, 120)}] P{prio} {title} — waiting on user")
    for work in store.list_work():
        tid = str(work.get("task_id") or "").strip()
        status = str(work.get("status") or "").strip()
        if not tid:
            continue
        if status in ("needs_input", "blocked", "failed"):
            title = _clip(work.get("title", tid), 120)
            where = str(work.get("workspace_id") or "?").strip()
            _add(tid, f"[{_clip(tid, 120)}] {title} — {status} (workspace {where})")
    return items


_EVENTS_PER_TURN = 12
_EVENTS_TITLE = "## New events since your last turn"
# The user's turn shows waiting events too, but a wake-up handles them.
_WAITING_EVENTS_TITLE = "## Events waiting for your next wake-up"
_RECENT_TITLE = "## Recent talk (before this fresh session)"
_FOCUS_TITLE = "## Focus (what matters now)"
_WORK_TITLE = "## Tracked work"
_OBLIGATIONS_TITLE = "## Pending obligations"
_ATTENTION_TITLE = "## Unified attention (48h active chats, topics & weekly cleanup)"
_MEMORY_TITLE = "## Memory that may help (use `claude-hub dot show <id>` for detail)"


def _attention_items(attention: Optional[dict[str, Any]]) -> list[dict[str, str]]:
    """Build masked, fingerprinted TurnPack items from a unified attention snapshot."""
    if not isinstance(attention, dict):
        return []
    items: list[dict[str, str]] = []
    seen_ids: set[str] = set()

    def _add(aid: str, body: str) -> None:
        clean_id = _clip(mask_secrets(aid), 120)
        clean_body = mask_secrets(body)
        if not clean_id or clean_id in seen_ids:
            return
        seen_ids.add(clean_id)
        items.append(_make_item(clean_id, _clip(clean_body, _LINE_CHARS)))

    for group in attention.get("active_chats_by_project") or []:
        if not isinstance(group, dict):
            continue
        project = _clip(mask_secrets(str(group.get("project") or "General")), 48)
        chats = group.get("chats") or []
        if not isinstance(chats, list) or not chats:
            continue
        snippets: list[str] = []
        for chat in chats[:4]:
            if not isinstance(chat, dict):
                continue
            title = _clip(mask_secrets(str(chat.get("title") or "Untitled")), 56)
            summary = _clip(mask_secrets(str(chat.get("summary") or "")), 72)
            snippets.append(f"{title} ({summary})" if summary else title)
        if snippets:
            group_key = f"chat-group:{project}"
            _add(group_key, f"[{project}] active chats: " + "; ".join(snippets))

    for topic in attention.get("active_topics") or []:
        if not isinstance(topic, dict):
            continue
        tid = str(topic.get("id") or "topic").strip()
        title = _clip(mask_secrets(str(topic.get("title") or tid)), 80)
        dirty_list = [
            _clip(mask_secrets(str(item)), 40)
            for item in (topic.get("dirty_branches") or [])
            if str(item).strip()
        ]
        dirty = f" [dirty: {', '.join(dirty_list[:3])}]" if dirty_list else ""
        summary = _clip(mask_secrets(str(topic.get("summary") or "")), 90)
        detail = f" — {summary}" if summary else ""
        _add(f"topic:{tid}", f"[topic:{_clip(tid, 40)}] {title}{dirty}{detail}")

    for parked in attention.get("friday_parked_review") or []:
        if not isinstance(parked, dict):
            continue
        akey = str(
            parked.get("action_key") or parked.get("id") or parked.get("task_id") or ""
        ).strip()
        if not akey:
            continue
        label = _clip(mask_secrets(str(parked.get("label") or parked.get("title") or akey)), 120)
        count = int(parked.get("remind_count") or 2)
        _add(
            f"friday:{akey}",
            f"[Friday cleanup · parked x{count}] {label} — ask user keep or drop",
        )
    return items


def _event_lines(events: list[dict[str, Any]]) -> list[str]:
    lines = []
    if len(events) > _EVENTS_PER_TURN:
        lines.append(
            f"- ({len(events) - _EVENTS_PER_TURN} older events stay unread for a later turn; "
            "see `claude-hub dot inbox`)"
        )
    for event in events[-_EVENTS_PER_TURN:]:
        if event.get("kind") == EXTERNAL_EVENT or event.get("trust_level") == "external_untrusted":
            lines.append(render_external_event(event))
            continue
        card = f" (card {event['card_id']})" if event.get("card_id") else ""
        action = (
            " Consider a brief update if useful; [quiet] is fine if there is nothing new "
            "worth reporting. Task acceptance still requires user authorization."
            if event.get("kind") == "task_review_passed"
            else ""
        )
        lines.append(
            f"- {event.get('kind', 'event')}: {_clip(event.get('text', ''), 400)}{card}{action}"
        )
    return lines


def reach_note(source: str, feishu_bound: bool) -> str:
    """Where this turn came from, where Dot's answer goes, and whether
    ``claude-hub dot notify`` can reach the user on Feishu.

    ``source`` is ``feishu``, ``web``, ``wake``, ``patrol`` or ``tidy``.
    """
    if source == "feishu":
        return (
            "Reach: the user wrote from Feishu; the last message of your turn goes back "
            "to their Feishu chat. Keep it short: conclusion first, a few bullets."
        )
    if source == "web":
        line = "Reach: the user wrote in the web Chat; your answer shows there."
        if feishu_bound:
            return line + " A Feishu bot is bound to this Chat, but they are here now."
        return line
    turn_label = (
        "tidy" if source == "tidy" else "morning patrol" if source == "patrol" else "wake-up"
    )
    line = f"Reach: a Hub {turn_label}, not the user; your answer " "shows in the web Chat only."
    if feishu_bound:
        return line + (
            " A Feishu bot is bound and the user reads there: a task they asked for that "
            "is done, failed or needs them goes there with `claude-hub dot notify` "
            "(a card with --title and --tone)."
        )
    return line + " No Feishu bot is bound, so `claude-hub dot notify` cannot reach them."


def _build_recall_query(store: DotStore, user_text: str) -> str:
    parts = [user_text.strip()] if user_text.strip() else []
    for item in store.list_focus():
        title = str(item.get("title") or "").strip()
        if title:
            parts.append(title)
        steps = item.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if isinstance(step, dict) and step.get("status") == "active":
                    label = str(step.get("label") or "").strip()
                    if label:
                        parts.append(label)
    return " ".join(parts)


def _allowed_turn_scopes(store: DotStore) -> list[str]:
    scopes = {"contextual"}
    for item in store.list_work():
        ws_id = str(item.get("workspace_id") or "").strip()
        if ws_id:
            scopes.add(f"workspace:{ws_id}")
    return sorted(scopes)


def _should_use_incremental_diff(
    prev_snapshot: Optional[dict[str, Any]],
    *,
    first_turn: bool,
    session_turn: int,
    moment: datetime,
    force_baseline: bool = False,
) -> bool:
    """Return True when ``prev_snapshot`` is valid for consecutive-turn incremental diffing."""
    if force_baseline or first_turn or session_turn <= 1:
        return False
    if not isinstance(prev_snapshot, dict):
        return False
    sections = prev_snapshot.get("sections")
    if not isinstance(sections, dict):
        return False
    try:
        prev_turn = int(prev_snapshot.get("session_turn") or 0)
        baseline_turn = int(prev_snapshot.get("baseline_turn") or prev_turn)
    except (TypeError, ValueError):
        return False
    if prev_turn <= 0 or session_turn <= prev_turn:
        return False
    if (session_turn - baseline_turn) >= TURN_PACK_DIFF_MAX_TURNS:
        return False
    prev_at = _parse_iso_moment(prev_snapshot.get("at"))
    if prev_at is not None:
        delta = moment.astimezone(timezone.utc) - prev_at.astimezone(timezone.utc)
        if delta > TURN_PACK_DIFF_MAX_AGE or delta < timedelta(seconds=-60):
            return False
    return True


def _extract_prev_section_items(
    prev_snapshot: Optional[dict[str, Any]],
    section_key: str,
) -> list[dict[str, str]]:
    if not isinstance(prev_snapshot, dict):
        return []
    sections = prev_snapshot.get("sections")
    if not isinstance(sections, dict):
        return []
    sec = sections.get(section_key)
    if not isinstance(sec, dict):
        return []
    raw_items = sec.get("items")
    if not isinstance(raw_items, list):
        return []
    cleaned: list[dict[str, str]] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        iid = str(entry.get("id") or "").strip()
        body = str(entry.get("body") or "").strip()
        ihash = str(entry.get("hash") or "").strip() or _fingerprint_text(body)
        if iid:
            cleaned.append({"id": iid, "body": body, "hash": ihash})
    return cleaned


def _build_diff_entries(
    curr_items: list[dict[str, str]],
    prev_items: list[dict[str, str]],
    *,
    is_baseline: bool,
    empty_placeholder: Optional[str] = None,
    empty_unchanged: str = "- (unchanged: none)",
) -> list[tuple[str, str, Any]]:
    """Build ``(line, entry_kind, payload)`` entries for a stateful TurnPack section."""
    if is_baseline:
        if not curr_items:
            return [(empty_placeholder, "empty", None)] if empty_placeholder else []
        return [(f"- {item['body']}", "full", item) for item in curr_items]

    curr_sig = [(x["id"], x["hash"]) for x in curr_items]
    prev_sig = [(x["id"], x["hash"]) for x in prev_items]
    if curr_sig == prev_sig:
        if not curr_items:
            return [(empty_unchanged, "unchanged_empty", None)] if empty_placeholder else []
        ids_str = ", ".join(f"[{item['id']}]" for item in curr_items)
        return [
            (
                f"- (unchanged ({len(curr_items)}): {_clip(ids_str, 180)})",
                "unchanged_all",
                list(curr_items),
            )
        ]

    prev_by_id = {item["id"]: item for item in prev_items}
    curr_by_id = {item["id"]: item for item in curr_items}
    entries: list[tuple[str, str, Any]] = []
    unchanged_items: list[dict[str, str]] = []

    for item in curr_items:
        iid = item["id"]
        if iid not in prev_by_id:
            entries.append((f"+ {item['body']}", "added", item))
        elif item["hash"] != prev_by_id[iid]["hash"]:
            entries.append((f"~ {item['body']}", "changed", item))
        else:
            unchanged_items.append(item)

    for old_item in prev_items:
        oid = old_item["id"]
        if oid not in curr_by_id:
            entries.append((f"- [{oid}] (removed)", "removed", oid))

    if unchanged_items:
        ids_str = ", ".join(f"[{item['id']}]" for item in unchanged_items)
        entries.append(
            (
                f"- ({len(unchanged_items)} unchanged: {_clip(ids_str, 180)})",
                "unchanged_part",
                unchanged_items,
            )
        )

    if not entries and empty_placeholder:
        entries.append((empty_placeholder, "empty", None))
    return entries


def _resolve_injected_items(
    curr_items: list[dict[str, str]],
    prev_items: list[dict[str, str]],
    kept_entries: list[tuple[str, str, Any]],
    *,
    is_baseline: bool,
) -> list[dict[str, str]]:
    """Compute the post-turn injected item state after ``TURN_PACK_CHARS`` line budgeting."""
    if is_baseline:
        return [payload for _line, kind, payload in kept_entries if kind == "full"]
    if not kept_entries:
        return list(prev_items)
    if any(kind == "unchanged_all" for _line, kind, _payload in kept_entries):
        return list(curr_items)
    if any(kind in ("empty", "unchanged_empty") for _line, kind, _payload in kept_entries):
        return []

    prev_by_id = {item["id"]: item for item in prev_items}
    curr_by_id = {item["id"]: item for item in curr_items}
    accepted_updates: dict[str, dict[str, str]] = {}
    accepted_removals: set[str] = set()

    for _line, kind, payload in kept_entries:
        if kind in ("added", "changed") and isinstance(payload, dict):
            accepted_updates[payload["id"]] = payload
        elif kind == "removed":
            accepted_removals.add(str(payload))

    injected: list[dict[str, str]] = []
    for item in curr_items:
        iid = item["id"]
        if iid in accepted_updates:
            injected.append(accepted_updates[iid])
        elif iid in prev_by_id:
            injected.append(prev_by_id[iid])

    for old_item in prev_items:
        oid = old_item["id"]
        if oid not in curr_by_id and oid not in accepted_removals:
            injected.append(old_item)

    return injected


def reset_turn_pack_snapshot(store: DotStore) -> None:
    """Clear the cached TurnPack snapshot on ``store`` so the next turn emits a baseline."""
    setattr(store, "_turn_pack_snapshot", None)


def build_turn_pack(
    store: DotStore,
    index: Optional[DotIndex],
    text: str,
    *,
    first_turn: bool,
    session_turn: int,
    now: Optional[datetime] = None,
    recall: bool = True,
    inbox: bool = True,
    wake: bool = True,
    reach: str = "",
    exclude_event_ids: Optional[set[str]] = None,
    previous_snapshot: Any = _SNAPSHOT_OMITTED,
    obligations: Optional[Any] = None,
    attention: Optional[dict[str, Any]] = None,
    force_baseline: bool = False,
) -> TurnPack:
    """Assemble the per-turn context; a section that does not fit is cut or skipped.

    On consecutive turns within the same session, Focus, Tracked work, Memory,
    and Pending obligations are diffed against the previous turn's injected
    snapshot (`+` added, `~` changed, `-` removed, or a 1-line unchanged marker).
    Full baselines are sent automatically on the first turn, after rotation, or
    when the previous turn is older than ``TURN_PACK_DIFF_MAX_AGE``.
    """
    moment = (now or datetime.now()).astimezone()
    if previous_snapshot is _SNAPSHOT_OMITTED:
        resolved_prev: Optional[dict[str, Any]] = None
        if not first_turn and session_turn > 1:
            cached_snap = getattr(store, "_turn_pack_snapshot", None)
            if isinstance(cached_snap, dict):
                resolved_prev = cached_snap
            elif store.home.exists() and (store.home / "state.json").exists():
                try:
                    state_snap = store._read_json("state.json", {}).get("turn_pack_snapshot")
                    if isinstance(state_snap, dict):
                        resolved_prev = state_snap
                except Exception:
                    resolved_prev = None
    elif isinstance(previous_snapshot, dict):
        resolved_prev = previous_snapshot
    else:
        resolved_prev = None

    is_incremental = _should_use_incremental_diff(
        resolved_prev,
        first_turn=first_turn,
        session_turn=session_turn,
        moment=moment,
        force_baseline=force_baseline,
    )
    is_baseline = not is_incremental

    mode_suffix = " · incremental diff (+/~/-)" if is_incremental else ""
    header = (
        f"{DOT_CONTEXT_HEADER}\n"
        f"Now: {moment.strftime('%Y-%m-%d %a %H:%M %Z')} · session turn {session_turn}{mode_suffix}"
    )
    if reach:
        header += "\n" + reach

    events = store.list_inbox(due_only=wake) if inbox else []
    if exclude_event_ids:
        events = [event for event in events if str(event.get("id") or "") not in exclude_event_ids]
    if wake:
        events = [event for event in events if triggers_wake(event)]

    curr_focus = _take_items(_focus_items(store), _FOCUS_CHARS)
    # The newest work is last; a cut drops the oldest.
    curr_work = _take_items(_work_items(store), _WORK_CHARS, newest_last=True)
    curr_obligations = _take_items(_obligation_items(store, obligations), _OBLIGATIONS_CHARS)
    curr_attention = _take_items(_attention_items(attention), _ATTENTION_CHARS)

    prev_focus = _extract_prev_section_items(resolved_prev, "focus")
    prev_work = _extract_prev_section_items(resolved_prev, "work")
    prev_obligations = _extract_prev_section_items(resolved_prev, "obligations")
    prev_attention = _extract_prev_section_items(resolved_prev, "attention")
    prev_memory = _extract_prev_section_items(resolved_prev, "memory")

    focus_entries = _build_diff_entries(
        curr_focus,
        prev_focus,
        is_baseline=is_baseline,
        empty_placeholder="- (empty — ask what matters)",
        empty_unchanged="- (unchanged: empty)",
    )
    work_entries = _build_diff_entries(
        curr_work,
        prev_work,
        is_baseline=is_baseline,
        empty_placeholder="- (none)",
        empty_unchanged="- (unchanged: none)",
    )

    section_specs: list[tuple[str, str, list[tuple[str, str, Any]]]] = [
        ("focus", _FOCUS_TITLE, focus_entries),
        ("work", _WORK_TITLE, work_entries),
    ]

    if curr_obligations or obligations is not None or (is_incremental and prev_obligations):
        obligation_entries = _build_diff_entries(
            curr_obligations,
            prev_obligations,
            is_baseline=is_baseline,
            empty_placeholder="- (none)",
            empty_unchanged="- (unchanged: none)",
        )
        if obligation_entries:
            section_specs.append(("obligations", _OBLIGATIONS_TITLE, obligation_entries))

    if curr_attention or (is_incremental and prev_attention):
        attention_entries = _build_diff_entries(
            curr_attention,
            prev_attention,
            is_baseline=is_baseline,
            empty_placeholder=None,
            empty_unchanged="- (unchanged: none)",
        )
        if attention_entries:
            section_specs.append(("attention", _ATTENTION_TITLE, attention_entries))

    events_title = _EVENTS_TITLE if wake else _WAITING_EVENTS_TITLE
    if events:
        event_entries = [(line, "event", None) for line in _event_lines(events)]
        section_specs.append(("events", events_title, event_entries))

    curr_memory: list[dict[str, str]] = []
    recall_succeeded = False
    if recall and recallable(text) and index is not None:
        query_text = _build_recall_query(store, text) if text.strip() else text
        try:
            hits = index.search(
                query_text,
                limit=6,
                include_episodic=False,
                scopes=_allowed_turn_scopes(store),
                min_relevance=1.0,
            )
            recall_succeeded = True
        except Exception:
            # A locked or broken index costs the recall, not the turn's whole pack.
            logger.warning("dot: recall failed", exc_info=True)
            hits = []
        if hits:
            curr_memory = _take_items(_memory_items(hits), _RECALL_CHARS)
        if recall_succeeded and (curr_memory or (is_incremental and prev_memory)):
            memory_entries = _build_diff_entries(
                curr_memory,
                prev_memory,
                is_baseline=is_baseline,
                empty_placeholder=None,
            )
            if memory_entries:
                section_specs.append(("memory", _MEMORY_TITLE, memory_entries))

    if first_turn:
        recent = store.recent_journal()
        if recent:
            recent_entries = [(f"- {line}", "recent", None) for line in recent]
            section_specs.append(("recent", _RECENT_TITLE, recent_entries))

    budget = TURN_PACK_CHARS - len(header)
    byte_budget = TURN_PACK_MAX_BYTES - len(header.encode("utf-8"))
    blocks = [header]
    shown_events = 0
    kept_by_section: dict[str, list[tuple[str, str, Any]]] = {}

    for sec_key, title, entries in section_specs:
        raw_lines = [entry[0] for entry in entries]
        title_bytes = len(title.encode("utf-8"))
        # The recent talk is oldest first: a cut keeps the latest exchanges.
        kept = _take_lines(
            raw_lines,
            max(budget - len(title) - 2, 0),
            newest_last=title == _RECENT_TITLE,
            byte_budget=max(byte_budget - title_bytes - 2, 0),
        )
        if not kept:
            continue
        if title == events_title:
            shown_events = len(kept) - (len(events) > _EVENTS_PER_TURN)
        kept_by_section[sec_key] = (
            entries[-len(kept) :] if title == _RECENT_TITLE else entries[: len(kept)]
        )
        block = title + "\n" + "\n".join(kept)
        blocks.append(block)
        budget -= len(block) + 2
        byte_budget -= len(block.encode("utf-8")) + 2

    injected_focus = _resolve_injected_items(
        curr_focus,
        prev_focus,
        kept_by_section.get("focus", []),
        is_baseline=is_baseline,
    )
    injected_work = _resolve_injected_items(
        curr_work,
        prev_work,
        kept_by_section.get("work", []),
        is_baseline=is_baseline,
    )
    if "obligations" in kept_by_section:
        injected_obligations = _resolve_injected_items(
            curr_obligations,
            prev_obligations,
            kept_by_section["obligations"],
            is_baseline=is_baseline,
        )
    else:
        injected_obligations = [] if is_baseline else prev_obligations

    if "attention" in kept_by_section:
        injected_attention = _resolve_injected_items(
            curr_attention,
            prev_attention,
            kept_by_section["attention"],
            is_baseline=is_baseline,
        )
    else:
        injected_attention = [] if is_baseline else prev_attention

    if "memory" in kept_by_section:
        injected_memory = _resolve_injected_items(
            curr_memory,
            prev_memory,
            kept_by_section["memory"],
            is_baseline=is_baseline,
        )
    else:
        injected_memory = [] if is_baseline else prev_memory

    baseline_at = (
        moment.isoformat()
        if is_baseline or not isinstance(resolved_prev, dict)
        else str(resolved_prev.get("baseline_at") or moment.isoformat())
    )
    baseline_turn = (
        session_turn
        if is_baseline or not isinstance(resolved_prev, dict)
        else int(resolved_prev.get("baseline_turn") or session_turn)
    )
    snapshot_sections: dict[str, Any] = {
        "focus": {
            "fingerprint": _fingerprint_items(injected_focus),
            "items": injected_focus,
        },
        "work": {
            "fingerprint": _fingerprint_items(injected_work),
            "items": injected_work,
        },
        "memory": {
            "fingerprint": _fingerprint_items(injected_memory),
            "items": injected_memory,
        },
        "obligations": {
            "fingerprint": _fingerprint_items(injected_obligations),
            "items": injected_obligations,
        },
    }
    if attention is not None or prev_attention or injected_attention:
        snapshot_sections["attention"] = {
            "fingerprint": _fingerprint_items(injected_attention),
            "items": injected_attention,
        }
    snapshot: dict[str, Any] = {
        "version": 1,
        "session_turn": session_turn,
        "at": moment.isoformat(),
        "baseline_at": baseline_at,
        "baseline_turn": baseline_turn,
        "is_incremental": is_incremental,
        "sections": snapshot_sections,
    }
    setattr(store, "_turn_pack_snapshot", snapshot)

    # Only events Dot actually saw are delivered; cut ones stay unread.
    shown = events[-_EVENTS_PER_TURN:][:shown_events] if shown_events > 0 else []
    eligible = [event for event in shown if event.get("id") and (wake or not triggers_wake(event))]
    max_seq = max((int(event.get("seq") or 0) for event in eligible), default=0)
    return TurnPack(
        text="\n\n".join(blocks),
        delivered_event_ids=[str(event["id"]) for event in eligible],
        max_delivered_seq=max_seq,
        is_incremental=is_incremental,
        snapshot=snapshot,
    )


def recall_worker_preferences(
    workspace_id: str,
    workspace_name: str,
    query: str,
    *,
    writable: bool = True,
    store: Optional[DotStore] = None,
) -> str:
    """Return a bounded User & Project Preferences block for worker/reviewer prompts.

    Safe no-op (returns ``""``) when Dot's memory home is not initialized.
    """
    try:
        resolved_store = store or DotStore(resolve_dot_home())
        if not resolved_store.home.exists() or not (resolved_store.home / "memory").exists():
            return ""
        all_cards = resolved_store.list_cards(include_archived=False)
    except Exception:
        return ""

    seen_ids: set[str] = set()
    lines: list[str] = []

    header = "User & project preferences (from Dot memory):"
    total_body_budget = max(_WORKER_PREF_TOTAL_CHARS - len(header) - 4, 0)
    always_budget = min(_WORKER_ALWAYS_CHARS, total_body_budget)

    always_shared = [
        card
        for card in _ranked(all_cards)
        if card.scope == "always" and card.shared_with_workers and not is_episodic_card(card)
    ]
    if always_shared:
        count = len(always_shared)
        per_card_budget = max(56, (always_budget - count * 10) // count)
        id_cap = min(80, max(20, per_card_budget // 3))
        title_cap = min(100, max(24, per_card_budget // 2))
        detail_cap = min(220, max(16, per_card_budget - id_cap - title_cap))
        always_lines: list[str] = []
        for card in always_shared:
            seen_ids.add(card.id)
            detail_src = (
                (card.summary or card.body) if detail_cap < 120 else (card.body or card.summary)
            )
            detail = _clip(detail_src, detail_cap)
            always_lines.append(
                f"- [{_clip(card.id, id_cap)}] {_clip(card.title, title_cap)}"
                + (f": {detail}" if detail else "")
            )
        joined_len = sum(len(line) for line in always_lines) + max(len(always_lines) - 1, 0)
        if joined_len <= always_budget:
            lines.extend(always_lines)
        else:
            overflow_reserve = 220
            inline_always = _take_lines(always_lines, max(always_budget - overflow_reserve, 0))
            omitted_cards = always_shared[len(inline_always) :]
            lines.extend(inline_always)
            if omitted_cards:
                omitted_ids = ", ".join(_clip(c.id, 40) for c in omitted_cards)
                overflow_line = (
                    f"- (+{len(omitted_cards)} standing guardrails; inspect via `claude-hub dot show <id>`: "
                    f"{_clip(omitted_ids, max(always_budget - sum(len(x) + 1 for x in inline_always) - 72, 40))})"
                )
                lines.append(overflow_line)

    used_by_always = sum(len(line) for line in lines) + max(len(lines) - 1, 0)
    contextual_budget = min(
        _WORKER_CONTEXTUAL_CHARS,
        max(total_body_budget - used_by_always - (1 if lines else 0), 0),
    )

    allowed_scopes = {"contextual"}
    if workspace_id:
        allowed_scopes.add(f"workspace:{workspace_id}")
    if workspace_name:
        allowed_scopes.add(f"workspace:{workspace_name}")

    if query and recallable(query) and contextual_budget > 40:
        try:
            idx = DotIndex(resolved_store)
            hits = idx.search(
                query,
                limit=6,
                include_archived=False,
                include_episodic=False,
                scopes=sorted(allowed_scopes),
                shared_with_workers=True,
                min_relevance=1.0,
            )
        except Exception:
            hits = []
        contextual_candidates: list[str] = []
        for hit in hits:
            if hit.id in seen_ids:
                continue
            seen_ids.add(hit.id)
            detail = _clip(hit.body or hit.summary, 220)
            contextual_candidates.append(
                f"- [{_clip(hit.id, 80)}] {_clip(hit.title, 100)}"
                + (f": {detail}" if detail else "")
            )
            if len(contextual_candidates) >= 4:
                break
        lines.extend(_take_lines(contextual_candidates, contextual_budget))

    if not lines:
        return ""
    header_bytes = len(header.encode("utf-8"))
    kept = _take_lines(
        lines,
        total_body_budget,
        byte_budget=max(_WORKER_PREF_MAX_BYTES - header_bytes - 4, 0),
    )
    if not kept:
        return ""
    return header + "\n" + "\n".join(kept) + "\n\n"
