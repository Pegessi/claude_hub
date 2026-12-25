"""Sleep Evolution Feishu interactive digest card builder and idempotent callback executor.

Bridges ``card.action.trigger`` callbacks from Feishu to Stream 2's
``sleep_evolution.py`` CLI without blocking Feishu's 3-second webhook timeout:

* Resolves ``sleep_evolution.py`` from
  ``~/.local/share/wzh-personal-skills/main/scripts/sleep_evolution.py`` with
  fallback to ``~/.local/src/wzh-personal-skills/scripts/sleep_evolution.py``
  (overridable via ``CLAUDE_HUB_SLEEP_EVOLUTION_SCRIPT``).
* Reads digest JSON files under
  ``~/.local/state/agent-skills/sleep_evolution/digests/<digest_id>.json``
  (overridable via ``CLAUDE_HUB_SLEEP_EVOLUTION_DIGESTS_DIR``).
* Enforces in-process single-flight keyed by ``(digest_id, item_id, decision)``
  plus per-item mutating exclusivity and terminal-state idempotency so double
  clicks or Feishu retries never run duplicate merges/rejects.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sys
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional

from .agent_stream.redaction import mask_secrets
from .feishu_message_format import (
    FeishuMessagePayload,
    _prepare_post_markdown,
    _sanitize_plain_text,
    build_feishu_message_payload,
)

logger = logging.getLogger(__name__)

SLEEP_EVOLUTION_ACTION_KIND = "sleep_evolution"
SLEEP_EVOLUTION_DECISIONS = frozenset({"accept", "diff", "reject"})
SLEEP_EVOLUTION_SCRIPT_ENV = "CLAUDE_HUB_SLEEP_EVOLUTION_SCRIPT"
SLEEP_EVOLUTION_DIGESTS_DIR_ENV = "CLAUDE_HUB_SLEEP_EVOLUTION_DIGESTS_DIR"

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
# A machine-local home directory is never shown on a card; ``~`` keeps the shape.
_LOCAL_HOME_PATH_RE = re.compile(r"/(?:home|Users)/[^/\s\"'`]+")
_MAX_ITEM_TITLE_CHARS = 140
# The raw outlet token (``skill_patch`` / ``workspace_lesson``) stays verbatim.
_MAX_ITEM_OUTLET_CHARS = 40
_MAX_CHANGE_SUMMARY_CHARS = 180
_MAX_HIGHLIGHTS = 4
_MAX_HIGHLIGHT_CHARS = 160
_MAX_SUMMARY_CHARS = 300
_MAX_FOOTER_CHARS = 240
# ``_format_change_stats`` returns this when a v1 item carries no statistics at all.
_PENDING_DIFF_PLACEHOLDER = "待查看 diff"
# Card callbacks are off in this Chat, so the buttons cannot answer: ask for text.
_NO_CALLBACK_RECOMMENDATION = (
    "本群未开通卡片回调，按钮暂不可用；请直接在聊天里回复审批结果"
    "（例如「合并生效 第 1 项」或「驳回 第 2 项」）。"
)
# A digest mention inside a notice: ``digest-YYYYMMDD-HHMMSS-<hex>``.
_SLEEP_DIGEST_MENTION_RE = re.compile(r"\b(digest-\d{8}-\d{6}-[0-9a-fA-F]{4,16})\b")
_TERMINAL_ACCEPTED = frozenset({"accept", "accepted", "applied", "merged", "done"})
_TERMINAL_REJECTED = frozenset({"reject", "rejected", "blocked", "dismissed"})
_MAX_CARD_BYTES = 28_000
_MAX_CARD_ITEMS = 12
_MAX_TRACKED_ITEM_STATES = 512
DEFAULT_MAX_DIFF_REPLY_CHARS = 3_500
_ACCEPT_TIMEOUT_SECONDS = 120.0
_REJECT_TIMEOUT_SECONDS = 30.0
_DIFF_TIMEOUT_SECONDS = 30.0

SleepEvolutionDecision = Literal["accept", "diff", "reject"]


@dataclass(frozen=True)
class SleepEvolutionCommandResult:
    """Normalized outcome from ``sleep_evolution.py apply-decision``."""

    ok: bool
    returncode: int
    payload: dict[str, Any]
    raw_stdout: str
    raw_stderr: str
    error: str = ""


DecisionRunner = Callable[
    [Path, str, str, SleepEvolutionDecision, float],
    Awaitable[SleepEvolutionCommandResult],
]
CardUpdater = Callable[[str, str, Mapping[str, object]], Awaitable[bool]]
MessageReplier = Callable[[str, str, str, FeishuMessagePayload], Awaitable[bool]]


def is_valid_sleep_evolution_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_SAFE_ID_RE.fullmatch(value))


def resolve_sleep_evolution_script() -> Optional[Path]:
    """Locate ``sleep_evolution.py`` via env override, installed share path, or src fallback."""
    override = (os.environ.get(SLEEP_EVOLUTION_SCRIPT_ENV) or "").strip()
    if override:
        cand = Path(override).expanduser()
        return cand if cand.is_file() else None
    home = Path.home()
    candidates = (
        home
        / ".local"
        / "share"
        / "wzh-personal-skills"
        / "main"
        / "scripts"
        / "sleep_evolution.py",
        home / ".local" / "src" / "wzh-personal-skills" / "scripts" / "sleep_evolution.py",
    )
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def resolve_sleep_evolution_digests_dir() -> Path:
    """Resolve the Sleep Evolution digests directory."""
    override = (os.environ.get(SLEEP_EVOLUTION_DIGESTS_DIR_ENV) or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "state" / "agent-skills" / "sleep_evolution" / "digests"


def load_sleep_evolution_digest(
    digest_id: str,
    *,
    digests_dir: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Safely load ``<digests_dir>/<digest_id>.json`` without allowing path traversal."""
    if not is_valid_sleep_evolution_id(digest_id):
        return None
    root = (digests_dir or resolve_sleep_evolution_digests_dir()).expanduser().resolve(strict=False)
    target = (root / f"{digest_id}.json").resolve(strict=False)
    if target.parent != root or not target.is_file():
        return None
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _python_bin() -> str:
    return shutil.which("python3") or sys.executable


def _strip_local_paths(text: str) -> str:
    """Collapse a machine-local home path to ``~`` so the card never leaks it."""
    return _LOCAL_HOME_PATH_RE.sub("~", text)


def _clip_at_natural_break(cleaned: str, limit: int) -> str:
    """Cut ``cleaned`` at a sentence/clause boundary instead of mid-word."""
    head = cleaned[:limit]
    floor = max(int(limit * 0.6), 1)
    cut = -1
    for index in range(len(head) - 1, floor - 1, -1):
        if head[index] in "。；！？;!?":
            cut = index + 1
            break
    if cut < 0:
        for index in range(len(head) - 1, floor - 1, -1):
            if head[index] in "，、,：:/ ":
                cut = index
                break
    tail = (head if cut < 0 else head[:cut]).rstrip()
    return (tail or head.rstrip()) + "…"


def _clip(text: Any, limit: int) -> str:
    """Mask secrets, drop machine-local paths, and clip at a natural boundary."""
    cleaned = _strip_local_paths(mask_secrets(" ".join(str(text or "").split())))
    if len(cleaned) <= limit:
        return cleaned
    return _clip_at_natural_break(cleaned, limit)


def _format_evidence(item: Mapping[str, Any], limit: int = 240) -> str:
    raw = (
        item.get("friction_evidence") or item.get("evidence_summary") or item.get("pitfall_summary")
    )
    if not raw:
        raw = item.get("evidence") or item.get("summary") or ""
    if isinstance(raw, list):
        parts = [_clip(entry, 120) for entry in raw[:3] if str(entry or "").strip()]
        return _clip("；".join(parts), limit)
    if isinstance(raw, Mapping):
        parts = [
            f"{k}: {_clip(v, 80)}"
            for k, v in list(raw.items())[:3]
            if v is not None and str(v).strip()
        ]
        return _clip("；".join(parts), limit)
    return _clip(raw, limit)


_BULLET_SPLIT_RE = re.compile(r"\n+|\s+[-*•]\s+|；|;\s")
_EVIDENCE_MARKER_RE = re.compile(r"\((\d{1,2})\)\s*")


def _split_evidence_points(raw: str, limit: int = 3) -> list[str]:
    """Split a v1 ``friction_evidence`` blob into its numbered points.

    The stored evidence reads ``Across slices …: (1) … (2) … ``; rendering those
    points as separate bullets is what keeps the card readable. A bare
    provenance prefix (ending in ``:``) is dropped when points follow it.
    """
    parts = [segment.strip() for segment in _EVIDENCE_MARKER_RE.split(raw) if segment]
    parts = [segment for segment in parts if segment and not segment.isdigit()]
    if len(parts) > 1 and parts[0].rstrip().endswith((":", "：")):
        parts = parts[1:]
    if len(parts) < 2:
        return []
    return [_clip(part, _MAX_HIGHLIGHT_CHARS) for part in parts[:limit]]


def _format_evidence_bullets(item: Mapping[str, Any]) -> list[str]:
    """Bullets for a v1 digest item that has only free-text pitfall evidence."""
    for key in ("friction_evidence", "evidence_summary", "pitfall_summary", "evidence"):
        raw = item.get(key)
        if isinstance(raw, str) and raw.strip():
            return _split_evidence_points(raw)
    return []


def _format_highlights(item: Mapping[str, Any]) -> list[str]:
    """Return 2-4 plain-language digest v2 ``highlights``; empty for v1 digests."""
    raw = item.get("highlights") or item.get("bullet_points") or item.get("key_points")
    parts: list[str] = []
    if isinstance(raw, str):
        parts = [seg.strip() for seg in _BULLET_SPLIT_RE.split(raw)]
    elif isinstance(raw, (list, tuple)):
        for entry in raw:
            if isinstance(entry, Mapping):
                text = entry.get("detail") or entry.get("text") or entry.get("title") or ""
                parts.append(str(text))
            else:
                parts.append(str(entry or ""))
    return [_clip(part, _MAX_HIGHLIGHT_CHARS) for part in parts if part.strip()][:_MAX_HIGHLIGHTS]


_DIFF_STAT_LINE_RE = re.compile(r"^(?P<path>.+?)\s*\|\s*(?P<count>\d+)\s*(?P<bar>[+\-]+)?\s*$")


def _format_diff_stat(raw: str) -> str:
    """Summarize a multi-line ``git diff --stat`` blob as files and line counts."""
    files = added = removed = 0
    for line in raw.splitlines():
        match = _DIFF_STAT_LINE_RE.match(line.strip())
        if match is None:
            continue
        files += 1
        bar = match.group("bar") or ""
        added += bar.count("+")
        removed += bar.count("-")
    if not files:
        return ""
    return f"{files} 个文件，+{added} / -{removed}"


def _format_change_stats(item: Mapping[str, Any]) -> str:
    raw = (
        item.get("change_stats")
        or item.get("diff_stats")
        or item.get("stats")
        or item.get("changes")
    )
    if isinstance(raw, str) and raw.strip():
        return _clip(raw, 120)
    if isinstance(raw, Mapping):
        files = raw.get("files") or raw.get("files_changed") or raw.get("file_count")
        added = raw.get("insertions") if raw.get("insertions") is not None else raw.get("added")
        removed = raw.get("deletions") if raw.get("deletions") is not None else raw.get("removed")
        bits: list[str] = []
        if files is not None:
            bits.append(f"{files} 个文件")
        if added is not None or removed is not None:
            bits.append(f"+{int(added or 0)} / -{int(removed or 0)}")
        if bits:
            return ", ".join(bits)
    diff_stat = item.get("diff_stat") or item.get("stat")
    if isinstance(diff_stat, str) and diff_stat.strip():
        summarized = _format_diff_stat(diff_stat)
        if summarized:
            return summarized
        single_line = " ".join(diff_stat.split())
        if single_line:
            return _clip(single_line, 120)
    files_changed = item.get("files_changed")
    if isinstance(files_changed, list) and files_changed:
        return f"{len(files_changed)} 个文件"
    return "待查看 diff"


def _format_change_summary(item: Mapping[str, Any]) -> str:
    """Prefer the digest v2 one-line ``change_summary`` over derived diff statistics."""
    for key in ("change_summary", "change_overview"):
        raw = item.get(key)
        if isinstance(raw, str) and raw.strip():
            return _clip(raw, _MAX_CHANGE_SUMMARY_CHARS)
        if isinstance(raw, Mapping):
            text = raw.get("summary") or raw.get("text") or ""
            if str(text).strip():
                return _clip(text, _MAX_CHANGE_SUMMARY_CHARS)
    return _format_change_stats(item)


def _normalize_item_status(raw_status: Any) -> str:
    low = str(raw_status or "").strip().lower()
    if low in _TERMINAL_ACCEPTED:
        return "accepted"
    if low in _TERMINAL_REJECTED:
        return "rejected"
    if low in {"processing", "in_progress", "running"}:
        return "processing"
    if low in {"failed", "error"}:
        return "failed"
    return "pending"


def _status_badge(status: str) -> str:
    return {
        "accepted": "✅ 已合并生效",
        "rejected": "❌ 已驳回",
        "processing": "⏳ 处理中",
        "failed": "⚠️ 执行失败（可重试）",
        "pending": "🟡 待确认",
    }.get(status, "🟡 待确认")


def _extract_digest_items(digest: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    for key in ("items", "candidates", "proposals", "evolutions"):
        raw = digest.get(key)
        if isinstance(raw, list):
            return [entry for entry in raw if isinstance(entry, Mapping)]
    return []


def _card_button(
    *,
    label: str,
    button_type: Literal["primary", "default", "danger"],
    digest_id: str,
    item_id: str,
    decision: SleepEvolutionDecision,
    disabled: bool,
) -> dict[str, object]:
    button: dict[str, object] = {
        "tag": "button",
        "text": {"tag": "plain_text", "content": _sanitize_plain_text(label)},
        "type": button_type,
        "disabled": disabled,
    }
    if not disabled:
        # Card 1.0 hands the callback payload back through ``action.value``.
        button["value"] = {
            "kind": SLEEP_EVOLUTION_ACTION_KIND,
            "digest_id": digest_id,
            "item_id": item_id,
            "decision": decision,
        }
    return button


def _card_markdown_element(content: str) -> dict[str, object]:
    """A card 1.0 rich-text block (``div`` + ``lark_md``)."""
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def build_sleep_evolution_digest_card(
    digest: Mapping[str, Any],
    *,
    item_states: Optional[Mapping[str, Mapping[str, Any]]] = None,
    title: Optional[str] = None,
    include_actions: bool = True,
) -> FeishuMessagePayload:
    """Build a Feishu **card 1.0** interactive digest card for a Sleep Evolution digest.

    Card 1.0 (``config``/``header``/``elements``) is deliberate. A Schema 2.0
    payload (``schema``/``body.elements``) can be answered with ``code=0`` by
    ``im/v1/messages`` and still render as the client-upgrade placeholder
    ("please upgrade your client") on a client that only renders cards 1.0, so
    the digest silently loses its body and every button. The same card 1.0
    payload renders natively for the same Bot and chat.

    Digest v2 fields are rendered when present and every v1 field is still read:

    * ``summary`` — one plain-language conclusion on the top line
      (``**结论**：…``).
    * ``outlet`` — the raw token in code style on the title line
      (``**1. `[skill_patch]` …**``), never translated into a Chinese label.
    * ``title`` — the candidate title (up to 140 characters, cut at a sentence
      or clause boundary instead of ending mid-word).
    * ``change_summary`` — rides in Chinese parentheses on the same title line
      (``（Draft MR !53，9 文件 +516/-47，自测全绿）``); falls back to the derived
      ``change_stats``/``diff_stat`` statistics. It never takes a line of its own.
    * ``highlights`` — 2-4 plain-language bullets per item, rendered as ``- …``
      with no section label. A v1 ``friction_evidence`` string is split into the
      same list instead.
    * ``mr_url`` / ``mr_number`` — the last entry of that list
      (``- **MR 链接**：[查看 MR](url)`` / ``[MR !57](url)``).
    * ``recommendation`` (``footer`` / ``footer_note`` / ``note``) — optional
      ``**建议**：…`` closing line.

    ``include_actions`` (default ``True``) controls the per-item callbacks: a Bot
    without card callbacks (``callback_enabled=False``) passes ``False`` so the
    card keeps its full 1.0 structure and every plain-language section while the
    ``action`` element is omitted — pressing a button could never reach Hub. In
    that case a digest without its own ``recommendation`` gets a default closing
    line that asks for a plain chat reply instead of pointing at missing buttons.

    With ``include_actions`` each item keeps its three callbacks: ``[合并生效]``
    (accept), ``[看 diff]`` (diff) and ``[驳回]`` (reject). Bodies are clipped and
    the item count is folded until the payload fits ``_MAX_CARD_BYTES``.
    """
    digest_id = str(digest.get("digest_id") or digest.get("id") or "").strip()
    if not is_valid_sleep_evolution_id(digest_id):
        raise ValueError("Sleep Evolution digest requires a valid digest_id")

    raw_items = _extract_digest_items(digest)[:_MAX_CARD_ITEMS]
    overrides = item_states or {}

    resolved_statuses: list[str] = []
    prepared_items: list[dict[str, Any]] = []
    for idx, raw_item in enumerate(raw_items):
        item_id = str(raw_item.get("item_id") or raw_item.get("id") or f"item-{idx + 1}").strip()
        if not is_valid_sleep_evolution_id(item_id):
            continue
        raw_override = overrides.get(item_id)
        override: Mapping[str, Any] = raw_override if isinstance(raw_override, Mapping) else {}
        status = _normalize_item_status(
            override.get("status")
            or override.get("decision")
            or raw_item.get("status")
            or raw_item.get("decision")
        )
        resolved_statuses.append(status)
        highlights = _format_highlights(raw_item)
        # The "no statistics yet" placeholder would only add noise to the title line.
        item_change = _format_change_summary(raw_item)
        if item_change == _PENDING_DIFF_PLACEHOLDER:
            item_change = ""
        prepared_items.append(
            {
                "item_id": item_id,
                "title": _clip(
                    raw_item.get("title") or raw_item.get("skill") or item_id,
                    _MAX_ITEM_TITLE_CHARS,
                ),
                "outlet": _clip(
                    raw_item.get("outlet") or raw_item.get("source_kind") or "",
                    _MAX_ITEM_OUTLET_CHARS,
                ),
                "change": item_change,
                "highlights": highlights,
                "evidence_bullets": [] if highlights else _format_evidence_bullets(raw_item),
                "evidence": "" if highlights else _format_evidence(raw_item),
                "status": status,
                "result_note": _clip(
                    override.get("summary")
                    or override.get("message")
                    or raw_item.get("result_note")
                    or "",
                    180,
                ),
                "mr_number": str(
                    raw_item.get("mr_number")
                    or override.get("mr_number")
                    or raw_item.get("mr")
                    or ""
                ).strip(),
                "mr_url": mask_secrets(
                    str(
                        override.get("mr_url")
                        or raw_item.get("mr_url")
                        or raw_item.get("url")
                        or ""
                    ).strip()
                ),
            }
        )

    heading_raw = title or str(digest.get("title") or f"睡眠进化日报 · {digest_id}")
    heading = _sanitize_plain_text(_clip(heading_raw, 80))
    if resolved_statuses and all(st in {"accepted", "rejected"} for st in resolved_statuses):
        template = "green"
    elif any(st == "failed" for st in resolved_statuses):
        template = "orange"
    else:
        template = "blue"

    def _safe_card_markdown(text: str) -> str:
        cleaned = _strip_local_paths(_sanitize_plain_text(mask_secrets(text)))
        cleaned = cleaned.replace("```", "``\u200b`").replace("~~~", "~~\u200b~")
        try:
            return _prepare_post_markdown(cleaned)
        except ValueError:
            return cleaned[:4000]

    def _assemble(highlight_limit: int, max_items: int) -> dict[str, object]:
        displayed = prepared_items[:max_items]
        elements: list[dict[str, object]] = []
        digest_summary = _clip(digest.get("summary") or "", _MAX_SUMMARY_CHARS)
        # ``recommendation`` is the documented closing field; the older footer aliases
        # stay supported so existing digests keep rendering.
        digest_recommendation = _clip(
            digest.get("recommendation")
            or digest.get("footer")
            or digest.get("footer_note")
            or digest.get("note")
            or "",
            _MAX_FOOTER_CHARS,
        )
        if not digest_recommendation and not include_actions:
            # Without card callbacks the buttons cannot answer, so the closing line asks
            # for a plain chat reply instead of pointing at buttons that are not there.
            digest_recommendation = _NO_CALLBACK_RECOMMENDATION
        pending_count = sum(1 for st in resolved_statuses if st in {"pending", "failed"})
        # One clean conclusion on top; the batch identity stays a quiet second line
        # instead of a bold label of its own.
        meta_lines: list[str] = []
        if digest_summary:
            meta_lines.append(f"**结论**：{digest_summary}")
        meta_lines.append(
            f"`{digest_id}` · 候选 {len(prepared_items)} 项 · 待处理 {pending_count} 项"
        )
        elements.append(_card_markdown_element(_safe_card_markdown("\n".join(meta_lines))))

        if not displayed:
            elements.append(_card_markdown_element("本批次暂无待确认的候选进化项。"))

        for idx, entry in enumerate(displayed, 1):
            # ``**1. `[skill_patch]` 标题（改了什么）**  🟡 待确认``: the outlet keeps its
            # raw token in code style, and the change summary rides in the same line
            # instead of occupying a machine-label line of its own.
            outlet_prefix = f"`[{entry['outlet']}]` " if entry["outlet"] else ""
            headline = entry["title"]
            if entry["change"]:
                headline += f"（{entry['change']}）"
            lines = [f"**{idx}. {outlet_prefix}{headline}**  {_status_badge(entry['status'])}"]
            points = entry["highlights"] or entry["evidence_bullets"]
            for point in points:
                lines.append(f"- {_clip(point, highlight_limit)}")
            if not points and entry["evidence"]:
                # A v1 digest whose evidence has no (1)(2)(3) markers still shows it.
                lines.append(f"- {_clip(entry['evidence'], highlight_limit)}")
            if entry["result_note"]:
                lines.append(entry["result_note"])
            # The MR is the last entry of the item list, never a labelled line of its own.
            if entry["mr_url"].startswith(("https://", "http://")):
                link_text = f"MR !{entry['mr_number']}" if entry["mr_number"] else "查看 MR"
                lines.append(f"- **MR 链接**：[{link_text}]({entry['mr_url']})")
            elif entry["mr_number"]:
                lines.append(f"- **MR 链接**：MR !{entry['mr_number']}")

            elements.append(_card_markdown_element(_safe_card_markdown("\n".join(lines))))
            if not include_actions:
                if idx < len(displayed):
                    elements.append({"tag": "hr"})
                continue
            mutating_disabled = entry["status"] in {"accepted", "rejected", "processing"}
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        _card_button(
                            label="合并生效",
                            button_type="primary",
                            digest_id=digest_id,
                            item_id=entry["item_id"],
                            decision="accept",
                            disabled=mutating_disabled,
                        ),
                        _card_button(
                            label="看 diff",
                            button_type="default",
                            digest_id=digest_id,
                            item_id=entry["item_id"],
                            decision="diff",
                            disabled=False,
                        ),
                        _card_button(
                            label="驳回",
                            button_type="danger",
                            digest_id=digest_id,
                            item_id=entry["item_id"],
                            decision="reject",
                            disabled=mutating_disabled,
                        ),
                    ],
                }
            )
            if idx < len(displayed):
                elements.append({"tag": "hr"})

        omitted = len(prepared_items) - len(displayed)
        if omitted > 0:
            elements.append(
                _card_markdown_element(
                    _safe_card_markdown(f"…（受飞书卡片大小限制，其余 {omitted} 项已折叠）")
                )
            )

        if digest_recommendation:
            elements.append(
                _card_markdown_element(_safe_card_markdown(f"**建议**：{digest_recommendation}"))
            )

        return {
            "config": {"wide_screen_mode": True, "update_multi": True},
            "header": {
                "title": {"tag": "plain_text", "content": heading},
                "template": template,
            },
            "elements": elements,
        }

    card = _assemble(_MAX_HIGHLIGHT_CHARS, len(prepared_items))
    for limit in (110, 70, 40):
        if len(json.dumps(card, ensure_ascii=False).encode("utf-8")) <= _MAX_CARD_BYTES:
            break
        card = _assemble(limit, len(prepared_items))
    count = len(prepared_items)
    while len(json.dumps(card, ensure_ascii=False).encode("utf-8")) > _MAX_CARD_BYTES and count > 1:
        count -= 1
        card = _assemble(40, count)
    return FeishuMessagePayload(msg_type="interactive", content=card)


def build_sleep_evolution_digest_card_by_id(
    digest_id: str,
    *,
    digests_dir: Optional[Path] = None,
    item_states: Optional[Mapping[str, Mapping[str, Any]]] = None,
    title: Optional[str] = None,
    include_actions: bool = True,
) -> Optional[FeishuMessagePayload]:
    """Load ``<digest_id>.json`` and render its Feishu interactive card, or ``None`` if absent."""
    digest = load_sleep_evolution_digest(digest_id, digests_dir=digests_dir)
    if digest is None:
        return None
    if not digest.get("digest_id"):
        digest = {**digest, "digest_id": digest_id}
    return build_sleep_evolution_digest_card(
        digest, item_states=item_states, title=title, include_actions=include_actions
    )


def promote_sleep_evolution_digest_card(
    text: str,
    *,
    title: Optional[str] = None,
    digests_dir: Optional[Path] = None,
    include_actions: bool = True,
) -> Optional[FeishuMessagePayload]:
    """Render the digest card named in a notice's text, or ``None`` when it cannot.

    A notice that mentions no digest keeps the summary card, and so does a digest
    whose JSON is missing or unreadable — but both outcomes are logged: silent
    degradation here once hid a digest card that Feishu rendered as a placeholder.
    A build error must never cost the notice itself, so it is caught here.
    """
    match = _SLEEP_DIGEST_MENTION_RE.search(text)
    if match is None:
        return None
    digest_id = match.group(1)
    try:
        card = build_sleep_evolution_digest_card_by_id(
            digest_id,
            digests_dir=digests_dir,
            title=(title.strip() if title and title.strip() else None),
            include_actions=include_actions,
        )
    except Exception:
        logger.warning(
            "Sleep Evolution digest card build failed; sending the summary notice instead "
            "digest_id=%s",
            digest_id,
            exc_info=True,
        )
        return None
    if card is None or card.msg_type != "interactive":
        logger.info(
            "Sleep Evolution digest card unavailable (missing or unreadable digest JSON); "
            "sending the summary notice instead digest_id=%s",
            digest_id,
        )
        return None
    logger.info("Sleep Evolution digest card promoted from the notice digest_id=%s", digest_id)
    return card


def format_sleep_evolution_diff_reply(
    *,
    digest_id: str,
    item_id: str,
    result: SleepEvolutionCommandResult,
    max_diff_chars: int = DEFAULT_MAX_DIFF_REPLY_CHARS,
) -> str:
    """Format a secret-masked, truncation-protected diff + MR link reply for Feishu."""
    payload = result.payload
    mr_url = mask_secrets(
        str(payload.get("mr_url") or payload.get("pr_url") or payload.get("url") or "").strip()
    )
    if not result.ok:
        detail = mask_secrets(
            str(result.error or payload.get("error") or result.raw_stderr or "执行失败").strip()
        )
        lines = [f"**睡眠进化 Diff 拉取失败** (`{digest_id}` / `{item_id}`)", "", detail[:800]]
        if mr_url:
            lines.extend(["", f"MR 链接：{mr_url}"])
        return "\n".join(lines)

    raw_diff = str(
        payload.get("diff")
        or payload.get("diff_preview")
        or payload.get("patch")
        or payload.get("content")
        or (result.raw_stdout if not payload else "")
        or ""
    ).strip()
    masked_diff = mask_secrets(raw_diff)
    # Neutralize embedded triple backticks so the fenced code block cannot break.
    safe_diff = masked_diff.replace("```", "``\u200b`")
    total_chars = len(safe_diff)
    truncated = False
    if total_chars > max_diff_chars:
        safe_diff = safe_diff[: max(max_diff_chars, 200)].rstrip()
        truncated = True

    lines = [f"**睡眠进化 Diff 预览** (`{digest_id}` / `{item_id}`)"]
    if mr_url:
        lines.append(f"MR 链接：{mr_url}")
    if safe_diff:
        lines.extend(["", "```diff", safe_diff, "```"])
    else:
        lines.extend(["", "（该候选项暂无可展示的 diff 内容）"])
    if truncated:
        lines.append(
            f"…（diff 已截断，原文共 {total_chars} 字符；完整改动请查看上方 MR 链接或本地分支）"
        )
    return "\n".join(lines)


def format_sleep_evolution_decision_reply(
    *,
    digest_id: str,
    item_id: str,
    decision: SleepEvolutionDecision,
    result: SleepEvolutionCommandResult,
) -> str:
    """Format a concise, secret-masked execution result reply for accept/reject."""
    payload = result.payload
    action_label = "合并生效" if decision == "accept" else "驳回拉黑"
    mr_url = mask_secrets(
        str(payload.get("mr_url") or payload.get("pr_url") or payload.get("url") or "").strip()
    )
    summary = _clip(
        payload.get("message")
        or payload.get("summary")
        or payload.get("detail")
        or (result.error if not result.ok else "已完成"),
        500,
    )
    if result.ok:
        lines = [f"✅ **睡眠进化{action_label}已完成** (`{digest_id}` / `{item_id}`)", "", summary]
    else:
        lines = [f"⚠️ **睡眠进化{action_label}失败** (`{digest_id}` / `{item_id}`)", "", summary]
    if mr_url:
        lines.extend(["", f"MR 链接：{mr_url}"])
    return "\n".join(lines)


async def default_sleep_evolution_runner(
    script_path: Path,
    digest_id: str,
    item_id: str,
    decision: SleepEvolutionDecision,
    timeout_seconds: float,
) -> SleepEvolutionCommandResult:
    """Execute ``python3 <sleep_evolution.py> apply-decision ... --actor feishu --json``."""
    argv = [
        _python_bin(),
        str(script_path),
        "apply-decision",
        "--digest-id",
        digest_id,
        "--item-id",
        item_id,
        "--decision",
        decision,
        "--actor",
        "feishu",
        "--json",
    ]
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except OSError:
            pass
        return SleepEvolutionCommandResult(
            ok=False,
            returncode=-1,
            payload={},
            raw_stdout="",
            raw_stderr="",
            error=f"sleep_evolution.py timed out after {int(timeout_seconds)}s",
        )

    stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    parsed: dict[str, Any] = {}
    if stdout_text:
        try:
            raw_json = json.loads(stdout_text)
            if isinstance(raw_json, dict):
                parsed = raw_json
        except ValueError:
            parsed = {}
    rc = proc.returncode if proc.returncode is not None else -1
    ok = rc == 0 and parsed.get("ok", True) is not False
    error = ""
    if not ok:
        error = str(
            parsed.get("error")
            or parsed.get("message")
            or stderr_text
            or stdout_text
            or f"exit code {rc}"
        ).strip()
    return SleepEvolutionCommandResult(
        ok=ok,
        returncode=rc,
        payload=parsed,
        raw_stdout=stdout_text,
        raw_stderr=stderr_text,
        error=mask_secrets(error),
    )


async def _default_patch_card(
    bot_id: str,
    message_id: str,
    card_content: Mapping[str, object],
) -> bool:
    from ..api import feishu_bot as bot
    from .feishu_bot import FeishuBotClient

    if not message_id:
        return False
    try:
        effective = bot._pool.effective(bot_id)
        client = FeishuBotClient(effective.config)
        await client.get_tenant_token()
        async with bot._gate(effective.bot_id):
            async with asyncio.timeout(15):
                await client.patch_message_card(message_id, card_content)
        return True
    except Exception:
        logger.warning(
            "sleep_evolution: failed to patch Feishu card bot=%s message=%s",
            bot_id,
            message_id,
            exc_info=True,
        )
        return False


async def _default_reply_message(
    bot_id: str,
    chat_id: str,
    message_id: str,
    payload: FeishuMessagePayload,
) -> bool:
    from ..api import feishu_bot as bot
    from .feishu_bot import FeishuBotClient

    try:
        effective = bot._pool.effective(bot_id)
        client = FeishuBotClient(effective.config)
        await client.get_tenant_token()
        async with bot._gate(effective.bot_id):
            async with asyncio.timeout(15):
                if message_id:
                    try:
                        await client.reply_message(
                            message_id,
                            payload.msg_type,
                            payload.content,
                        )
                        return True
                    except Exception:
                        logger.debug(
                            "sleep_evolution: reply_message failed; falling back to send_message",
                            exc_info=True,
                        )
                if chat_id:
                    await client.send_message(chat_id, payload.msg_type, payload.content)
                    return True
        return False
    except Exception:
        logger.warning(
            "sleep_evolution: failed to send Feishu reply bot=%s chat=%s",
            bot_id,
            chat_id,
            exc_info=True,
        )
        return False


@dataclass(frozen=True)
class SleepEvolutionSubmission:
    """Immediate webhook response + optional background task handle."""

    accepted: bool
    toast_type: Literal["info", "success", "warning", "error"]
    toast_text: str
    task: Optional[asyncio.Task[None]] = None
    duplicate: bool = False


class SleepEvolutionCoordinator:
    """In-process single-flight and terminal-state idempotency coordinator."""

    def __init__(
        self,
        *,
        script_resolver: Callable[[], Optional[Path]] = resolve_sleep_evolution_script,
        digests_dir_resolver: Callable[[], Path] = resolve_sleep_evolution_digests_dir,
        runner: DecisionRunner = default_sleep_evolution_runner,
        card_updater: CardUpdater = _default_patch_card,
        message_replier: MessageReplier = _default_reply_message,
    ) -> None:
        self._script_resolver = script_resolver
        self._digests_dir_resolver = digests_dir_resolver
        self._runner = runner
        self._card_updater = card_updater
        self._message_replier = message_replier
        self._in_flight: dict[tuple[str, str, str], asyncio.Task[None]] = {}
        self._mutating_in_flight: dict[tuple[str, str], str] = {}
        self._item_states: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()

    def reset(self) -> None:
        """Clear in-memory locks/states (for tests)."""
        for task in list(self._in_flight.values()):
            if not task.done():
                task.cancel()
        self._in_flight.clear()
        self._mutating_in_flight.clear()
        self._item_states.clear()

    async def shutdown(self) -> None:
        """Cancel and await any active background callback tasks on shutdown."""
        tasks = [task for task in list(self._in_flight.values()) if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._in_flight.clear()
        self._mutating_in_flight.clear()

    def _record_item_state(self, item_key: tuple[str, str], state: dict[str, Any]) -> None:
        self._item_states[item_key] = state
        self._item_states.move_to_end(item_key)
        while len(self._item_states) > _MAX_TRACKED_ITEM_STATES:
            self._item_states.popitem(last=False)

    def _persisted_item_status(self, digest_id: str, item_id: str) -> str:
        digest = load_sleep_evolution_digest(digest_id, digests_dir=self._digests_dir_resolver())
        if not digest:
            return "pending"
        for idx, item in enumerate(_extract_digest_items(digest)):
            iid = str(item.get("item_id") or item.get("id") or f"item-{idx + 1}").strip()
            if iid == item_id:
                return _normalize_item_status(item.get("status") or item.get("decision"))
        return "pending"

    def _current_item_status(self, digest_id: str, item_id: str) -> str:
        mem = self._item_states.get((digest_id, item_id))
        if isinstance(mem, Mapping):
            st = _normalize_item_status(mem.get("status"))
            if st in {"accepted", "rejected"}:
                return st
        return self._persisted_item_status(digest_id, item_id)

    def _digest_item_states(
        self,
        digest_id: str,
        *,
        settled_item_id: Optional[str] = None,
    ) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for (did, iid), state in self._item_states.items():
            if did == digest_id:
                result[iid] = dict(state)
        for (did, iid), mut_decision in self._mutating_in_flight.items():
            if did == digest_id and iid != settled_item_id:
                result[iid] = {
                    **result.get(iid, {}),
                    "status": "processing",
                    "decision": mut_decision,
                }
        return result

    def submit(
        self,
        *,
        bot_id: str,
        chat_id: str,
        message_id: str,
        digest_id: str,
        item_id: str,
        decision: SleepEvolutionDecision,
    ) -> SleepEvolutionSubmission:
        """Claim single-flight lock synchronously and launch background execution."""
        if not is_valid_sleep_evolution_id(digest_id) or not is_valid_sleep_evolution_id(item_id):
            raise ValueError("Invalid sleep_evolution digest_id or item_id")
        if decision not in SLEEP_EVOLUTION_DECISIONS:
            raise ValueError("Invalid sleep_evolution decision")

        flight_key = (digest_id, item_id, decision)
        existing_task = self._in_flight.get(flight_key)
        if existing_task is not None and not existing_task.done():
            return SleepEvolutionSubmission(
                accepted=False,
                toast_type="info",
                toast_text="该操作正在执行中，请勿重复点击",
                task=existing_task,
                duplicate=True,
            )

        item_key = (digest_id, item_id)
        if decision in {"accept", "reject"}:
            active_mut = self._mutating_in_flight.get(item_key)
            if active_mut is not None:
                return SleepEvolutionSubmission(
                    accepted=False,
                    toast_type="info",
                    toast_text="该候选进化正在处理中，请稍候",
                    duplicate=True,
                )
            terminal_status = self._current_item_status(digest_id, item_id)
            if terminal_status in {"accepted", "rejected"}:
                same = (terminal_status == "accepted" and decision == "accept") or (
                    terminal_status == "rejected" and decision == "reject"
                )
                return SleepEvolutionSubmission(
                    accepted=False,
                    toast_type="info" if same else "warning",
                    toast_text=(
                        "已完成，无需重复操作"
                        if same
                        else f"该项已处理（{_status_badge(terminal_status)}），无法变更"
                    ),
                    duplicate=True,
                )

        script_path = self._script_resolver()
        if script_path is None:
            return SleepEvolutionSubmission(
                accepted=False,
                toast_type="warning",
                toast_text="未找到 sleep_evolution.py，请先安装个人技能脚本",
                duplicate=False,
            )

        if decision in {"accept", "reject"}:
            self._mutating_in_flight[item_key] = decision

        task = asyncio.create_task(
            self._execute_background(
                script_path=script_path,
                bot_id=bot_id,
                chat_id=chat_id,
                message_id=message_id,
                digest_id=digest_id,
                item_id=item_id,
                decision=decision,
            ),
            name=f"sleep-evolution:{digest_id}:{item_id}:{decision}",
        )
        self._in_flight[flight_key] = task

        toast_by_decision = {
            "accept": "已接收合并请求，正在后台执行…",
            "reject": "已接收驳回请求，正在记录…",
            "diff": "正在拉取 diff 详情…",
        }
        return SleepEvolutionSubmission(
            accepted=True,
            toast_type="info",
            toast_text=toast_by_decision[decision],
            task=task,
            duplicate=False,
        )

    async def _execute_background(
        self,
        *,
        script_path: Path,
        bot_id: str,
        chat_id: str,
        message_id: str,
        digest_id: str,
        item_id: str,
        decision: SleepEvolutionDecision,
    ) -> None:
        flight_key = (digest_id, item_id, decision)
        item_key = (digest_id, item_id)
        timeout = (
            _ACCEPT_TIMEOUT_SECONDS
            if decision == "accept"
            else (_REJECT_TIMEOUT_SECONDS if decision == "reject" else _DIFF_TIMEOUT_SECONDS)
        )
        try:
            try:
                result = await self._runner(script_path, digest_id, item_id, decision, timeout)
            except Exception as exc:
                logger.exception(
                    "sleep_evolution runner raised digest=%s item=%s decision=%s",
                    digest_id,
                    item_id,
                    decision,
                )
                result = SleepEvolutionCommandResult(
                    ok=False,
                    returncode=-1,
                    payload={},
                    raw_stdout="",
                    raw_stderr="",
                    error=mask_secrets(str(exc) or type(exc).__name__),
                )

            if decision == "diff":
                reply_md = format_sleep_evolution_diff_reply(
                    digest_id=digest_id,
                    item_id=item_id,
                    result=result,
                )
                try:
                    await self._message_replier(
                        bot_id,
                        chat_id,
                        message_id,
                        build_feishu_message_payload(reply_md),
                    )
                except Exception:
                    logger.exception(
                        "sleep_evolution diff reply failed digest=%s item=%s",
                        digest_id,
                        item_id,
                    )
                return

            new_status = (
                ("accepted" if decision == "accept" else "rejected") if result.ok else "failed"
            )
            self._record_item_state(
                item_key,
                {
                    "status": new_status,
                    "decision": decision,
                    "summary": _clip(
                        result.payload.get("message")
                        or result.payload.get("summary")
                        or result.error
                        or ("已合并生效" if new_status == "accepted" else "已驳回"),
                        180,
                    ),
                    "mr_url": mask_secrets(
                        str(
                            result.payload.get("mr_url")
                            or result.payload.get("pr_url")
                            or result.payload.get("url")
                            or ""
                        ).strip()
                    ),
                },
            )
            # Keep _mutating_in_flight held through card patch so a concurrent
            # opposite click cannot race and overwrite the card update; exclude
            # only this settling item from the "processing" overlay.
            try:
                updated_card = build_sleep_evolution_digest_card_by_id(
                    digest_id,
                    digests_dir=self._digests_dir_resolver(),
                    item_states=self._digest_item_states(digest_id, settled_item_id=item_id),
                )
                if updated_card is not None and message_id:
                    await self._card_updater(bot_id, message_id, updated_card.content)
            except Exception:
                logger.exception(
                    "sleep_evolution card update failed digest=%s item=%s",
                    digest_id,
                    item_id,
                )

            try:
                reply_md = format_sleep_evolution_decision_reply(
                    digest_id=digest_id,
                    item_id=item_id,
                    decision=decision,
                    result=result,
                )
                await self._message_replier(
                    bot_id,
                    chat_id,
                    message_id,
                    build_feishu_message_payload(reply_md),
                )
            except Exception:
                logger.exception(
                    "sleep_evolution decision reply failed digest=%s item=%s",
                    digest_id,
                    item_id,
                )
        finally:
            if self._in_flight.get(flight_key) is asyncio.current_task():
                self._in_flight.pop(flight_key, None)
            if self._mutating_in_flight.get(item_key) == decision:
                self._mutating_in_flight.pop(item_key, None)


sleep_evolution_coordinator = SleepEvolutionCoordinator()
