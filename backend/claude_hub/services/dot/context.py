"""Build Dot's context packs and worker/reviewer preference blocks.

Two packs keep Dot's mind small and fresh:

* the **session pack** (role, tool guide, delegation rules, brief lessons, and
  standing `scope="always"` cards) is passed as the system prompt and stays
  fixed for one provider session;
* the **turn pack** (time, focus, open work, new events, recalled cards and, on
  a session's first turn, the recent talk) is rebuilt for every turn.

Both have hard size caps so memory growth never floods the conversation.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from .events_gateway import EXTERNAL_EVENT, render_external_event, triggers_wake
from .index import DotIndex, is_episodic_card, recallable
from .lessons import session_rules
from .prompts import DOT_CONTEXT_HEADER, TOOL_GUIDE, TURN_RULES
from .storage.store import DotStore
from .store import DEFAULT_NAME, Card, resolve_dot_home, utc_now

logger = logging.getLogger(__name__)

SESSION_PACK_CHARS = 12000
TURN_PACK_CHARS = 5000
_LESSONS_CHARS = 1800
_ALWAYS_CARDS_CHARS = 1800
_RECALL_CHARS = 1200
# Focus and work come first; caps keep room for events and recalled memory behind them.
_FOCUS_CHARS = 1600
_WORK_CHARS = 1400
_LINE_CHARS = 240
_WORKER_ALWAYS_CHARS = 1200
_WORKER_CONTEXTUAL_CHARS = 600
_WORKER_PREF_TOTAL_CHARS = 1800


def _clip(text: str, limit: int = _LINE_CHARS) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _card_line(card: Card) -> str:
    detail = card.summary or card.body
    summary = f" — {_clip(detail)}" if detail else ""
    return f"- [{_clip(card.id, 120)}] {_clip(card.title, 120)}{summary}"


def _take_lines(lines: Iterable[str], budget: int, *, newest_last: bool = False) -> list[str]:
    """Lines from the front that fit ``budget``; from the back when the newest are last."""
    ordered = list(lines)
    taken: list[str] = []
    used = 0
    for line in reversed(ordered) if newest_last else ordered:
        if used + len(line) + 1 > budget:
            break
        taken.append(line)
        used += len(line) + 1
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
        kept = _take_lines(lines, max(budget - sep, 0))
        if len(kept) < len(lines) and section_name not in cuts:
            cuts.append(section_name)
        if not kept:
            continue
        rendered = "\n".join(kept)
        parts.append(rendered)
        budget -= sep + len(rendered)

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
        kept = _take_lines(lines, line_budget)
        if len(kept) < len(lines) and section_name not in cuts:
            cuts.append(section_name)
        if not kept:
            continue
        block = title + "\n" + "\n".join(kept)
        parts.append(block)
        budget -= sep + len(block)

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


def _focus_lines(store: DotStore) -> list[str]:
    lines = []
    for item in store.list_focus():
        why = f" — {_clip(item.get('why', ''), 120)}" if item.get("why") else ""
        steps = _render_focus_steps(item.get("steps"))
        waiting = item.get("waiting_on")
        wait_note = f" (waiting on {waiting})" if waiting in ("user", "agent") else ""
        lines.append(
            f"- [{item.get('id')}] P{item.get('priority', 3)} "
            f"{_clip(item.get('title', ''), 120)}{why}{steps}{wait_note}"
        )
    return lines


def _work_lines(store: DotStore) -> list[str]:
    lines = []
    for item in store.list_work():
        state = item.get("status") or "unknown"
        where = item.get("workspace_id") or "?"
        tracking = "watched" if item.get("watched") else "delegated"
        lines.append(
            f"- [{item.get('task_id')}] {_clip(item.get('title', ''), 120)} — {state} "
            f"({tracking}; workspace {where})"
        )
    return lines[-15:]


_EVENTS_PER_TURN = 12
_EVENTS_TITLE = "## New events since your last turn"
# The user's turn shows waiting events too, but a wake-up handles them.
_WAITING_EVENTS_TITLE = "## Events waiting for your next wake-up"
_RECENT_TITLE = "## Recent talk (before this fresh session)"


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
) -> TurnPack:
    """Assemble the per-turn context; a section that does not fit is cut or skipped.

    On the user's turn, only passive external events are eligible for
    acknowledgement. Wake-triggering events stay unread for the next wake-up.
    ``reach`` is the ``reach_note`` line.
    """
    moment = (now or datetime.now()).astimezone()
    header = (
        f"{DOT_CONTEXT_HEADER}\n"
        f"Now: {moment.strftime('%Y-%m-%d %a %H:%M %Z')} · session turn {session_turn}"
    )
    if reach:
        header += "\n" + reach
    events = store.list_inbox(due_only=wake) if inbox else []
    if exclude_event_ids:
        events = [event for event in events if str(event.get("id") or "") not in exclude_event_ids]
    if wake:
        events = [event for event in events if triggers_wake(event)]
    focus = _take_lines(_focus_lines(store), _FOCUS_CHARS)
    # The newest work is last; a cut drops the oldest.
    work = _take_lines(_work_lines(store), _WORK_CHARS, newest_last=True)
    sections: list[tuple[str, list[str]]] = [
        ("## Focus (what matters now)", focus or ["- (empty — ask what matters)"]),
        ("## Tracked work", work or ["- (none)"]),
    ]
    events_title = _EVENTS_TITLE if wake else _WAITING_EVENTS_TITLE
    if events:
        sections.append((events_title, _event_lines(events)))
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
        except Exception:
            # A locked or broken index costs the recall, not the turn's whole pack.
            logger.warning("dot: recall failed", exc_info=True)
            hits = []
        if hits:
            recall_lines = _take_lines(
                [
                    f"- [{_clip(hit.id, 120)}] ({hit.kind}) {_clip(hit.title, 120)}"
                    + (
                        f" — {_clip(hit.body or hit.summary, 220)}"
                        if (hit.body or hit.summary)
                        else ""
                    )
                    for hit in hits[:6]
                ],
                _RECALL_CHARS,
            )
            if recall_lines:
                sections.append(
                    (
                        "## Memory that may help (use `claude-hub dot show <id>` for detail)",
                        recall_lines,
                    )
                )
    if first_turn:
        recent = store.recent_journal()
        if recent:
            sections.append((_RECENT_TITLE, [f"- {line}" for line in recent]))

    budget = TURN_PACK_CHARS - len(header)
    blocks = [header]
    shown_events = 0
    for title, lines in sections:
        # The recent talk is oldest first: a cut keeps the latest exchanges.
        kept = _take_lines(
            lines, max(budget - len(title) - 2, 0), newest_last=title == _RECENT_TITLE
        )
        if not kept:
            continue
        if title == events_title:
            shown_events = len(kept) - (len(events) > _EVENTS_PER_TURN)
        block = title + "\n" + "\n".join(kept)
        blocks.append(block)
        budget -= len(block) + 2
    # Only events Dot actually saw are delivered; cut ones stay unread.
    shown = events[-_EVENTS_PER_TURN:][:shown_events] if shown_events > 0 else []
    eligible = [event for event in shown if event.get("id") and (wake or not triggers_wake(event))]
    max_seq = max((int(event.get("seq") or 0) for event in eligible), default=0)
    return TurnPack(
        text="\n\n".join(blocks),
        delivered_event_ids=[str(event["id"]) for event in eligible],
        max_delivered_seq=max_seq,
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
    kept = _take_lines(lines, total_body_budget)
    if not kept:
        return ""
    return header + "\n" + "\n".join(kept) + "\n\n"
