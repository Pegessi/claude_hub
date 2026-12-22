"""Dot focus, work, lesson, and unified event inbox memory collections."""

from __future__ import annotations

import hashlib
import os
from typing import Literal

from claude_hub.services.dot.storage.cards import (
    FOCUS_LIMIT,
    LESSON_RULE_LIMIT,
    Any,
    Iterable,
    Optional,
    _lesson_tasks,
    _lesson_votes,
    _priority,
    lesson_score,
    uuid,
)
from claude_hub.services.dot.storage.repository import DotRepository
from claude_hub.services.hub_events import HubEventStream

FOCUS_STEP_STATUSES = ("done", "active", "todo")
FOCUS_WAITING_ON = ("user", "agent")
ACTION_REMIND_PARK_THRESHOLD = 2
_ATTENTION_REMINDERS_FILE = "attention_reminders.json"


def _clean_focus_steps(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("steps must be a list of {label, status} items")
    cleaned: list[dict[str, str]] = []
    for entry in raw:
        if isinstance(entry, str):
            label = " ".join(entry.split())
            status = "todo"
        elif isinstance(entry, dict):
            label = " ".join(str(entry.get("label") or "").split())
            status = str(entry.get("status") or "todo").strip()
        else:
            raise ValueError("each step must have a label and status")
        if not label:
            raise ValueError("each step requires a non-empty label")
        if status not in FOCUS_STEP_STATUSES:
            raise ValueError("step status must be done, active or todo")
        cleaned.append({"label": label[:200], "status": status})
    return cleaned[:20]


def _clean_waiting_on(raw: Any) -> Optional[Literal["user", "agent"]]:
    if raw is None or raw == "":
        return None
    val = str(raw).strip()
    if val not in FOCUS_WAITING_ON:
        raise ValueError("waiting_on must be 'user', 'agent', or null")
    return "user" if val == "user" else "agent"


class DotMemoryStore(DotRepository):

    # ── focus ───────────────────────────────────────────────────────────

    def list_focus(self, *, include_closed: bool = False) -> list[dict[str, Any]]:
        self.ensure()
        items = [item for item in self._read_json("focus.json", []) if isinstance(item, dict)]
        if not include_closed:
            items = [item for item in items if item.get("status", "active") == "active"]
        # Stable: same priority keeps the order items were added in.
        return sorted(items, key=_priority)

    def add_focus(
        self,
        title: str,
        why: str = "",
        priority: int = 3,
        *,
        steps: Optional[list[dict[str, str]]] = None,
        waiting_on: Optional[str] = None,
        remind_count: int = 0,
    ) -> dict[str, Any]:
        title = title.strip()
        if not title:
            raise ValueError("title is required")
        cleaned_steps = _clean_focus_steps(steps)
        cleaned_waiting = _clean_waiting_on(waiting_on)
        with self._lock:
            items = self._read_json("focus.json", [], update=True)
            active = [item for item in items if item.get("status", "active") == "active"]
            if len(active) >= FOCUS_LIMIT:
                raise ValueError(f"focus is full ({FOCUS_LIMIT} active); close or drop one first")
            item: dict[str, Any] = {
                "id": f"f-{uuid.uuid4().hex[:6]}",
                "title": title,
                "why": why.strip(),
                "priority": max(1, min(5, int(priority))),
                "status": "active",
                "steps": cleaned_steps,
                "waiting_on": cleaned_waiting,
                "remind_count": max(0, int(remind_count or 0)),
                "created": self._now_iso(),
                "updated": self._now_iso(),
            }
            items.append(item)
            self._write_json("focus.json", items)
            return item

    def update_focus(self, focus_id: str, **changes: Any) -> Optional[dict[str, Any]]:
        with self._lock:
            items = self._read_json("focus.json", [], update=True)
            for item in items:
                if item.get("id") != focus_id:
                    continue
                meaningful_keys = {"title", "why", "steps", "waiting_on", "status"}
                meaningful_applied = False
                for key in (
                    "title",
                    "why",
                    "priority",
                    "status",
                    "steps",
                    "waiting_on",
                    "remind_count",
                ):
                    if key not in changes:
                        continue
                    value = changes.get(key)
                    if value is None and key not in ("waiting_on",):
                        continue
                    if key == "title":
                        value = str(value).strip()
                        if not value:
                            raise ValueError("title is required")
                    elif key == "priority":
                        value = max(1, min(5, int(value if value is not None else 3)))
                    elif key == "status":
                        if value not in ("active", "done", "dropped"):
                            raise ValueError("status must be active, done or dropped")
                        if value == "active" != item.get("status", "active"):
                            active = [
                                one for one in items if one.get("status", "active") == "active"
                            ]
                            if len(active) >= FOCUS_LIMIT:
                                raise ValueError(
                                    f"focus is full ({FOCUS_LIMIT} active); close or drop one first"
                                )
                    elif key == "steps":
                        value = _clean_focus_steps(value)
                    elif key == "waiting_on":
                        value = _clean_waiting_on(value)
                    elif key == "remind_count":
                        value = max(0, int(value or 0))
                    item[key] = value
                    if key in meaningful_keys:
                        meaningful_applied = True
                item.setdefault("steps", [])
                item.setdefault("waiting_on", None)
                item.setdefault("remind_count", 0)
                if meaningful_applied and "remind_count" not in changes:
                    item["remind_count"] = 0
                item["updated"] = self._now_iso()
                self._write_json("focus.json", items)
                if meaningful_applied:
                    drop_records = (
                        item.get("status", "active") != "active" or item.get("waiting_on") != "user"
                    )
                    self._reset_focus_action_reminders_locked(
                        focus_id,
                        remove=drop_records,
                    )
                return dict(item)
        return None

    # ── action-level reminder backoff ───────────────────────────────────

    def _reset_focus_action_reminders_locked(self, focus_id: str, *, remove: bool = False) -> int:
        raw = self._read_json(_ATTENTION_REMINDERS_FILE, {}, update=True)
        if not isinstance(raw, dict) or not raw:
            return 0
        prefix = f"focus:{focus_id}:step:"
        exact = f"focus:{focus_id}"
        changed = 0
        now_stamp = self._now_iso()
        for key in list(raw.keys()):
            if key != exact and not key.startswith(prefix):
                continue
            if remove:
                raw.pop(key, None)
            else:
                entry = raw.get(key)
                if isinstance(entry, dict):
                    entry["remind_count"] = 0
                    entry["status"] = "active"
                    entry["parked_at"] = None
                    entry["last_reminded_stamp"] = None
                    entry["last_weekly_prompt_stamp"] = None
                    entry["updated"] = now_stamp
            changed += 1
        if changed:
            self._write_json(_ATTENTION_REMINDERS_FILE, raw)
        return changed

    def list_action_reminders(self) -> dict[str, dict[str, Any]]:
        """Return persisted action-level reminder records keyed by ``action_key``."""
        self.ensure()
        raw = self._read_json(_ATTENTION_REMINDERS_FILE, {})
        if not isinstance(raw, dict):
            return {}
        return {
            str(key): dict(val)
            for key, val in raw.items()
            if isinstance(key, str) and key and isinstance(val, dict)
        }

    def get_action_reminder(self, action_key: str) -> Optional[dict[str, Any]]:
        if not action_key:
            return None
        return self.list_action_reminders().get(action_key)

    def advance_action_reminder(
        self,
        action_key: str,
        *,
        kind: str,
        ref_id: str,
        label: str,
        fingerprint: str = "",
        stamp: str = "",
        baseline_count: int = 0,
    ) -> dict[str, Any]:
        """Increment an action's reminder counter and auto-park once ``remind_count >= 2``."""
        key = str(action_key or "").strip()
        if not key:
            raise ValueError("action_key is required")
        self.ensure()
        with self._lock:
            raw = self._read_json(_ATTENTION_REMINDERS_FILE, {}, update=True)
            if not isinstance(raw, dict):
                raw = {}
            existing = raw.get(key) if isinstance(raw.get(key), dict) else None
            now_stamp = self._now_iso()
            same_fp = bool(
                existing is not None
                and (
                    not fingerprint
                    or not existing.get("fingerprint")
                    or existing.get("fingerprint") == fingerprint
                )
            )
            if (
                existing is not None
                and stamp
                and existing.get("last_reminded_stamp") == stamp
                and same_fp
            ):
                return dict(existing)
            if existing is not None and same_fp:
                prev_count = max(int(existing.get("remind_count") or 0), int(baseline_count or 0))
            elif existing is not None and not same_fp:
                # Underlying state changed since last reminder -> fresh backoff window.
                prev_count = 0
            else:
                prev_count = max(0, int(baseline_count or 0))
            next_count = prev_count + 1
            parked = next_count >= ACTION_REMIND_PARK_THRESHOLD
            parked_at = (
                (existing.get("parked_at") if existing and same_fp else None) or now_stamp
                if parked
                else None
            )
            record: dict[str, Any] = {
                "action_key": key,
                "kind": str(kind or "action"),
                "ref_id": str(ref_id or ""),
                "label": str(label or "")[:240],
                "fingerprint": str(fingerprint or ""),
                "remind_count": next_count,
                "status": "parked" if parked else "active",
                "last_reminded_at": now_stamp,
                "last_reminded_stamp": stamp or None,
                "parked_at": parked_at,
                "last_weekly_prompt_stamp": (
                    existing.get("last_weekly_prompt_stamp") if existing and same_fp else None
                ),
                "updated": now_stamp,
            }
            raw[key] = record
            self._write_json(_ATTENTION_REMINDERS_FILE, raw)
            return dict(record)

    def acknowledge_action_reminder(
        self,
        action_key: str,
        *,
        fingerprint: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Reset an action's reminder backoff after user interaction."""
        key = str(action_key or "").strip()
        if not key:
            return None
        self.ensure()
        with self._lock:
            raw = self._read_json(_ATTENTION_REMINDERS_FILE, {}, update=True)
            if not isinstance(raw, dict):
                raw = {}
            existing = raw.get(key)
            now_stamp = self._now_iso()
            # Keep step-less Focus items in focus.json in sync so baseline_count
            # does not immediately re-park on the next obligation scan.
            if key.startswith("focus:") and ":step:" not in key:
                focus_id = key[len("focus:") :]
                if focus_id:
                    focus_items = self._read_json("focus.json", [], update=True)
                    focus_changed = False
                    for focus in focus_items:
                        if focus.get("id") == focus_id and int(focus.get("remind_count") or 0) != 0:
                            focus["remind_count"] = 0
                            focus["updated"] = now_stamp
                            focus_changed = True
                    if focus_changed:
                        self._write_json("focus.json", focus_items)
            if not isinstance(existing, dict):
                return None
            existing["remind_count"] = 0
            existing["status"] = "active"
            existing["parked_at"] = None
            existing["last_reminded_stamp"] = None
            existing["last_weekly_prompt_stamp"] = None
            if fingerprint is not None:
                existing["fingerprint"] = str(fingerprint)
            existing["updated"] = now_stamp
            raw[key] = existing
            self._write_json(_ATTENTION_REMINDERS_FILE, raw)
            return dict(existing)

    def mark_weekly_cleanup_prompted(
        self,
        action_keys: Iterable[str],
        *,
        stamp: str,
    ) -> int:
        """Record that parked actions were listed in the Friday weekly cleanup digest."""
        keys = [str(k).strip() for k in action_keys if str(k).strip()]
        if not keys or not stamp:
            return 0
        self.ensure()
        with self._lock:
            raw = self._read_json(_ATTENTION_REMINDERS_FILE, {}, update=True)
            if not isinstance(raw, dict):
                raw = {}
            updated = 0
            now_stamp = self._now_iso()
            for key in keys:
                entry = raw.get(key)
                if not isinstance(entry, dict):
                    entry = {
                        "action_key": key,
                        "kind": "action",
                        "ref_id": "",
                        "label": key,
                        "fingerprint": "",
                        "remind_count": ACTION_REMIND_PARK_THRESHOLD,
                        "status": "parked",
                        "parked_at": now_stamp,
                    }
                    raw[key] = entry
                if entry.get("last_weekly_prompt_stamp") != stamp:
                    entry["last_weekly_prompt_stamp"] = stamp
                    entry["updated"] = now_stamp
                    updated += 1
            if updated:
                self._write_json(_ATTENTION_REMINDERS_FILE, raw)
            return updated

    # ── work ────────────────────────────────────────────────────────────

    def list_work(self, *, include_closed: bool = False) -> list[dict[str, Any]]:
        self.ensure()
        items = [item for item in self._read_json("work.json", []) if isinstance(item, dict)]
        if not include_closed:
            items = [item for item in items if not item.get("closed")]
        return items

    def upsert_work(self, task_id: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            items = self._read_json("work.json", [], update=True)
            for item in items:
                if item.get("task_id") == task_id:
                    item.update({key: value for key, value in fields.items() if value is not None})
                    item["updated"] = self._now_iso()
                    break
            else:
                item = {"task_id": task_id, "created": self._now_iso(), "updated": self._now_iso()}
                item.update({key: value for key, value in fields.items() if value is not None})
                items.append(item)
            self._write_json("work.json", items)
            return dict(item)

    def get_work(self, task_id: str) -> Optional[dict[str, Any]]:
        for item in self.list_work(include_closed=True):
            if item.get("task_id") == task_id:
                return item
        return None

    def pending_reviews(self) -> list[dict[str, Any]]:
        """Delegated tasks Dot could still judge with an explicit `dot review`.

        Turn packs no longer surface these as a standing todo: the Workspace's
        own blind review and human acceptance own the gate. The list only backs
        the optional review command and first-pass review stats.
        """
        return [
            item
            for item in self.list_work(include_closed=True)
            # A watched task's brief was not Dot's; it is never judged.
            if item.get("review_due") and not item.get("stopped") and not item.get("watched")
        ]

    # ── lessons ─────────────────────────────────────────────────────────

    def list_lessons(self, *, include_dropped: bool = False) -> list[dict[str, Any]]:
        self.ensure()
        items = [item for item in self._read_json("lessons.json", []) if isinstance(item, dict)]
        if not include_dropped:
            items = [item for item in items if not item.get("dropped")]
        return items

    def get_lesson(self, lesson_id: str) -> Optional[dict[str, Any]]:
        for item in self.list_lessons(include_dropped=True):
            if item.get("id") == lesson_id:
                return item
        return None

    @staticmethod
    def _clean_rule(rule: str) -> str:
        clean = " ".join(rule.split())
        if not clean or len(clean) > LESSON_RULE_LIMIT:
            raise ValueError(f"a lesson is one rule of 1-{LESSON_RULE_LIMIT} characters")
        return clean

    def add_lesson(self, rule: str, task_id: Optional[str] = None) -> dict[str, Any]:
        clean = self._clean_rule(rule)
        self.ensure()
        with self._lock:
            items = self._read_json("lessons.json", [], update=True)
            stamp = self._now_iso()
            item = {
                "id": f"l-{uuid.uuid4().hex[:6]}",
                "rule": clean,
                "votes": 1,
                "tasks": [task_id] if task_id else [],
                "created": stamp,
                "seen": stamp,
            }
            items.append(item)
            self._write_json("lessons.json", items)
            return dict(item)

    def _change_lesson(self, lesson_id: str, change: Any) -> Optional[dict[str, Any]]:
        self.ensure()
        with self._lock:
            items = self._read_json("lessons.json", [], update=True)
            for item in items:
                if isinstance(item, dict) and item.get("id") == lesson_id:
                    change(item)
                    self._write_json("lessons.json", items)
                    return dict(item)
        return None

    def vote_lesson(
        self, lesson_id: str, task_id: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        """The same miss happened again: one more vote, and the lesson is fresh again.

        A vote for a merged lesson goes to the lesson it was merged into. One
        task votes a lesson once, however many review rounds it has. Returns
        None for an unknown id; raises ValueError when the lesson was dropped
        (the user said it is wrong; a vote must not bring it back).
        """
        self.ensure()
        with self._lock:
            items = [
                item
                for item in self._read_json("lessons.json", [], update=True)
                if isinstance(item, dict)
            ]
            by_id = {item.get("id"): item for item in items}
            item = by_id.get(lesson_id)
            hops = 0
            while item is not None and item.get("merged_into") and hops < len(items):
                item, hops = by_id.get(item["merged_into"]), hops + 1
            if item is None:
                return None
            if item.get("dropped"):
                raise ValueError(f"lesson {item.get('id')} is dropped; write a new rule instead")
            if task_id and task_id in _lesson_tasks(item):
                return dict(item)
            now = self._utc_now()
            item["weight"] = round(lesson_score(item, now) + 1, 3)
            item["votes"] = _lesson_votes(item) + 1
            item["seen"] = now.isoformat(timespec="seconds")
            if task_id:
                item["tasks"] = [*_lesson_tasks(item), task_id][-20:]
            self._write_json("lessons.json", items)
            return dict(item)

    def update_lesson(
        self, lesson_id: str, *, rule: Optional[str] = None, dropped: Optional[bool] = None
    ) -> Optional[dict[str, Any]]:
        clean = self._clean_rule(rule) if rule is not None else None

        def update(item: dict[str, Any]) -> None:
            if clean is not None:
                item["rule"] = clean
            if dropped:
                item["dropped"] = True
            elif dropped is False:
                item.pop("dropped", None)

        return self._change_lesson(lesson_id, update)

    def merge_lessons(self, keep_id: str, other_ids: Iterable[str]) -> dict[str, Any]:
        """Fold lessons that say the same thing into one; strength, votes and tasks add up.

        Raises KeyError for an unknown id, ValueError when ``keep_id`` is dropped.
        """
        others = [other for other in dict.fromkeys(other_ids) if other != keep_id]
        self.ensure()
        with self._lock:
            items = [
                item
                for item in self._read_json("lessons.json", [], update=True)
                if isinstance(item, dict)
            ]
            by_id = {item.get("id"): item for item in items}
            keep = by_id.get(keep_id)
            missing = [other for other in others if other not in by_id]
            if keep is None or missing:
                raise KeyError(keep_id if keep is None else missing[0])
            if keep.get("dropped"):
                where = keep.get("merged_into")
                raise ValueError(
                    f"{keep_id} was merged into {where}; merge into that"
                    if where
                    else f"{keep_id} is dropped; keep a live lesson"
                )
            now = self._utc_now()
            # Strength is decayed to today first, so old votes count for what they are worth now.
            weight = lesson_score(keep, now)
            for other in others:
                item = by_id[other]
                if item.get("dropped"):
                    continue
                weight += lesson_score(item, now)
                keep["votes"] = _lesson_votes(keep) + _lesson_votes(item)
                keep["tasks"] = list(dict.fromkeys([*_lesson_tasks(keep), *_lesson_tasks(item)]))[
                    -20:
                ]
                item["dropped"] = True
                item["merged_into"] = keep_id
            keep["weight"] = round(weight, 3)
            keep["seen"] = now.isoformat(timespec="seconds")
            self._write_json("lessons.json", items)
            return dict(keep)

    # ── event stream / inbox projection ─────────────────────────────────

    @property
    def events(self) -> HubEventStream:
        """Unified SQLite event stream backing Dot's inbox."""
        return HubEventStream(self.home)

    def list_inbox(
        self,
        *,
        unread_only: bool = True,
        due_only: bool = False,
        now_epoch: Optional[float] = None,
    ) -> list[dict[str, Any]]:
        self.ensure()
        records = self.events.list_events(
            subscriber="dot",
            unread_only=unread_only,
            due_only=due_only,
            now_epoch=now_epoch,
        )
        return [rec.to_inbox_dict() for rec in records]

    def add_inbox(self, kind: str, text: str, **extra: Any) -> dict[str, Any]:
        """Add one event to the unified SQLite HubEventStream."""
        self.ensure()
        raw_key = extra.get("key")
        dedupe_key = str(raw_key) if raw_key else f"dot:{kind}:{uuid.uuid4().hex[:12]}"
        source = str(extra.get("source") or "hub")
        severity_raw = str(extra.get("severity") or "")
        if severity_raw in ("urgent", "normal", "digest"):
            severity: Literal["urgent", "normal", "digest"] = severity_raw  # type: ignore[assignment]
        elif kind in ("task_failed", "task_needs_input", "task_stalled", "disk_alert"):
            severity = "urgent"
        else:
            severity = "normal"
        trust_level: Literal["trusted_internal", "external_untrusted"] = (
            "external_untrusted" if kind == "external_event" else "trusted_internal"
        )
        title, sep, summary = text.partition(" — ")
        if not sep:
            title = text[:220]
            summary = text
        topic = str(extra.get("topic") or extra.get("event_type") or f"hub.{kind}")
        user_payload = (
            dict(extra.get("payload") or {}) if isinstance(extra.get("payload"), dict) else {}
        )
        extra_preserved = {
            k: v
            for k, v in extra.items()
            if k
            not in {
                "key",
                "source",
                "severity",
                "topic",
                "event_type",
                "payload",
                "url",
                "task_id",
                "workspace_id",
                "card_id",
                "deliver_after",
                "now_epoch",
                "defer_quiet_window",
            }
        }
        payload_dict: dict[str, Any] = {
            **user_payload,
            "_text": text,
        }
        if extra.get("event_type"):
            payload_dict["_event_type"] = str(extra["event_type"])
        if extra_preserved:
            payload_dict["_extra"] = extra_preserved
        deliver_after = extra.get("deliver_after")
        now_epoch = extra.get("now_epoch")
        defer_quiet = extra.get("defer_quiet_window")
        if defer_quiet is None:
            defer_quiet = (
                "PYTEST_CURRENT_TEST" not in os.environ
                or os.environ.get("CLAUDE_HUB_ENABLE_QUIET_WINDOW_IN_TESTS") == "1"
            )
        rec, _ = self.events.publish(
            dedupe_key=dedupe_key,
            topic=topic,
            source=source,
            kind=kind,
            title=title[:220] or kind,
            summary=summary,
            severity=severity,
            trust_level=trust_level,
            subscriber="dot",
            url=str(extra.get("url") or ""),
            task_id=str(extra.get("task_id") or ""),
            workspace_id=str(extra.get("workspace_id") or ""),
            card_id=str(extra.get("card_id") or ""),
            payload=payload_dict,
            deliver_after=float(deliver_after) if deliver_after is not None else None,
            now_epoch=float(now_epoch) if now_epoch is not None else None,
            defer_quiet_window=bool(defer_quiet),
            allow_republish_when_read=(
                bool(raw_key)
                and kind not in {"external_event", "system.morning_patrol", "morning_patrol"}
            ),
        )
        return rec.to_inbox_dict()

    def mark_inbox_read(self, ids: Optional[Iterable[str]] = None) -> int:
        self.ensure()
        return self.events.mark_read(ids, subscriber="dot")

    def mark_inbox_unread(self, ids: Iterable[str]) -> int:
        self.ensure()
        return self.events.mark_unread(ids, subscriber="dot")
