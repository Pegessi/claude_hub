"""Dot's isolated nightly tidy: turn budget, prompt size and provider fallback."""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pytest import MonkeyPatch

from claude_hub.models import AgentType
from claude_hub.services import cross_reviewer, workspace_manager
from claude_hub.services.dot import DotStore
from claude_hub.services.dot import tidy as tidy_module
from claude_hub.services.dot.tidy import (
    _TIDY_JOURNAL_CHARS,
    _TIDY_JOURNAL_ENTRIES,
    _TIDY_TURN_TIMEOUT_SECONDS,
    build_isolated_tidy_prompt,
    default_tidy_model_caller,
)

#: The longest real tidy tool chain measured before the old 300 s cap killed it.
LONGEST_REAL_TIDY_SECONDS = 705.0


def _store_with_journal(tmp_path: Path, entries: list[str]) -> DotStore:
    store = DotStore(tmp_path / "dot")
    store.ensure()
    start = datetime(2026, 12, 20, 8, 0)
    for index, text in enumerate(entries):
        store.append_journal("dot", text, at=start + timedelta(minutes=index))
    return store


# ── turn budget ────────────────────────────────────────────────────────


def test_the_tidy_turn_budget_covers_a_long_real_tidy_chain() -> None:
    assert _TIDY_TURN_TIMEOUT_SECONDS == 900
    assert _TIDY_TURN_TIMEOUT_SECONDS > LONGEST_REAL_TIDY_SECONDS
    default = (
        inspect.signature(tidy_module._run_ephemeral_tidy_turn)
        .parameters["timeout_seconds"]
        .default
    )
    assert default == _TIDY_TURN_TIMEOUT_SECONDS


# ── journal and prompt budget ──────────────────────────────────────────


def test_recent_journal_bounds_the_whole_tail_not_each_entry(tmp_path: Path) -> None:
    store = _store_with_journal(tmp_path, [f"entry {index} " + "x" * 2000 for index in range(40)])

    recent = store.recent_journal(_TIDY_JOURNAL_ENTRIES, _TIDY_JOURNAL_CHARS)

    joined = "\n".join(recent)
    assert len(joined) <= _TIDY_JOURNAL_CHARS
    assert recent[-1].startswith("[") and "entry 39" in recent[-1]
    # The budget stops the page instead of only shortening every entry to fit it.
    assert 0 < len(recent) <= _TIDY_JOURNAL_ENTRIES
    assert "entry 0 " not in joined


def test_one_long_paste_cannot_crowd_out_the_turns_before_it(tmp_path: Path) -> None:
    entries = [f"note {index}" for index in range(7)] + ["pasted " + "z" * 5000]
    store = _store_with_journal(tmp_path, entries)

    recent = store.recent_journal()

    # Default page: 8 entries of 3200 characters, so 400 characters each.
    assert len(recent) == 8
    assert recent[-1].endswith("…") and "pasted" in recent[-1]
    assert max(len(line) for line in recent) <= 400
    assert len("\n".join(recent)) <= 3200


def test_recent_journal_keeps_a_short_page_whole(tmp_path: Path) -> None:
    store = _store_with_journal(tmp_path, [f"note {index}" for index in range(8)])

    recent = store.recent_journal()

    assert len(recent) == 8
    assert recent[-1].endswith("note 7")
    assert store.recent_journal(0, 6000) == []
    assert store.recent_journal(8, 0) == []


def test_isolated_tidy_prompt_stays_within_the_journal_budget(tmp_path: Path) -> None:
    store = _store_with_journal(tmp_path, [f"entry {index} " + "y" * 5000 for index in range(40)])

    prompt = build_isolated_tidy_prompt(store)

    assert "## Recent Journal Entries (since last pass)" in prompt
    journal_section = prompt.split("## Recent Journal Entries")[1]
    # The quoted page, plus two characters of list marker per line and the title.
    assert len(journal_section) <= _TIDY_JOURNAL_CHARS + 2 * _TIDY_JOURNAL_ENTRIES + 32
    # The same store built a prompt of ~48 KB before the budget bounded the page.
    assert len(prompt) < 12_000


# ── provider fallback ──────────────────────────────────────────────────


class _PriorityOrder:
    """Stand-in for Subagent Priority: cursor, then codex, then claude."""

    def __init__(self) -> None:
        self.allowed_calls: list[set[Any]] = []

    async def __call__(
        self, tier: str, *, allowed_agent_types: set[Any] | None = None, **_: Any
    ) -> tuple[Any, str | None, str | None, dict[str, str]] | None:
        self.allowed_calls.append(set(allowed_agent_types or ()))
        for agent_type in (AgentType.CURSOR, AgentType.CODEX, AgentType.CLAUDE):
            if allowed_agent_types is None or agent_type in allowed_agent_types:
                return agent_type, None, None, {}
        return None


@pytest.mark.asyncio
async def test_a_cursor_acp_auth_failure_falls_back_to_the_next_candidate(
    monkeypatch: MonkeyPatch,
) -> None:
    priority = _PriorityOrder()
    monkeypatch.setattr(cross_reviewer, "resolve_priority_target", priority)
    attempted: list[str] = []

    async def run(prompt: str, target: tuple[Any, str | None, str | None, dict[str, str]]) -> str:
        attempted.append(target[0].value)
        if target[0] == AgentType.CURSOR:
            raise RuntimeError("Dot isolated tidy turn error: Authentication required")
        return "tidy done"

    monkeypatch.setattr(tidy_module, "_run_tidy_target", run)

    assert await default_tidy_model_caller("prompt") == "tidy done"
    assert attempted == ["cursor", "codex"]
    # The fallback really walks the recorded order: cursor drops out of the pool.
    assert AgentType.CURSOR in priority.allowed_calls[0]
    assert AgentType.CURSOR not in priority.allowed_calls[1]


@pytest.mark.asyncio
async def test_a_fallback_target_runs_in_its_own_ephemeral_session(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(cross_reviewer, "resolve_priority_target", _PriorityOrder())
    monkeypatch.setattr(tidy_module, "_resolve_tidy_host_workspace_id", lambda: "ws-1")
    created: list[str] = []
    archived: list[str] = []
    turned: list[str] = []

    async def ensure(workspace_id: str, request: Any, **_: Any) -> Any:
        created.append(request.agent_type.value)
        return SimpleNamespace(id=f"session-{request.agent_type.value}")

    async def run_turn(session: Any, prompt: str, **_: Any) -> str:
        if session.id == "session-cursor":
            raise RuntimeError("Cursor ACP: Authentication required")
        turned.append(session.id)
        return "tidy done"

    async def archive(workspace_id: str, session_id: str) -> None:
        archived.append(session_id)

    monkeypatch.setattr(workspace_manager, "ensure_workspace_agent", ensure)
    monkeypatch.setattr(tidy_module, "_run_ephemeral_tidy_turn", run_turn)
    monkeypatch.setattr(tidy_module, "_shield_archive_tidy_session", archive)

    assert await default_tidy_model_caller("prompt") == "tidy done"
    assert created == ["cursor", "codex"]
    assert turned == ["session-codex"]
    assert archived == ["session-cursor", "session-codex"]


@pytest.mark.asyncio
async def test_a_tidy_that_cannot_start_anywhere_names_every_attempt(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(cross_reviewer, "resolve_priority_target", _PriorityOrder())

    async def run(prompt: str, target: tuple[Any, str | None, str | None, dict[str, str]]) -> str:
        raise RuntimeError(f"{target[0].value}: not logged in")

    monkeypatch.setattr(tidy_module, "_run_tidy_target", run)

    with pytest.raises(RuntimeError) as failure:
        await default_tidy_model_caller("prompt")
    assert "cursor, codex, claude" in str(failure.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("Dot isolated tidy turn timed out"),
        RuntimeError("Dot isolated tidy turn unexpectedly required approval"),
        RuntimeError("Dot isolated tidy turn ended with status failed"),
    ],
)
async def test_a_failure_another_candidate_cannot_fix_is_raised_as_is(
    monkeypatch: MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr(cross_reviewer, "resolve_priority_target", _PriorityOrder())
    attempted: list[str] = []

    async def run(prompt: str, target: tuple[Any, str | None, str | None, dict[str, str]]) -> str:
        attempted.append(target[0].value)
        raise error

    monkeypatch.setattr(tidy_module, "_run_tidy_target", run)

    with pytest.raises(type(error)):
        await default_tidy_model_caller("prompt")
    # A second 900 s window (or a retry that cannot help) would only cost the night.
    assert attempted == ["cursor"]
