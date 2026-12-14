"""Bounded salvage summary for a subagent turn that never returned an answer."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from claude_hub.models.agent_stream import AgentStreamEvent, AgentStreamEventType
from claude_hub.models.schema_domains.runtime import AgentType
from claude_hub.models.subagent import (
    SUBAGENT_SALVAGE_ERROR_MAX_CHARS,
    SUBAGENT_SALVAGE_MAX_STEPS,
    Subagent,
    SubagentSalvageDigest,
    SubagentTurn,
    SubagentTurnStatus,
)
from claude_hub.services import subagent_salvage as salvage
from claude_hub.services.subagent_salvage import (
    MAX_ASSISTANT_TEXT_CHARS,
    MAX_EVENTS,
    build_salvage_digest,
    collect_salvage,
    format_timeout_error,
    parse_workspace_porcelain,
    probe_workspace,
    render_salvage,
)


def _event(
    kind: AgentStreamEventType,
    payload: Dict[str, Any],
    *,
    turn_id: str = "subagent-turn-1",
) -> AgentStreamEvent:
    from datetime import datetime, timezone

    return AgentStreamEvent(
        stream_sequence=0,
        session_id="terminal-tab-tab",
        tab_id="tab",
        agent_type=AgentType.CODEX,
        type=kind,
        turn_id=turn_id,
        payload=payload,
        created_at=datetime.now(timezone.utc),
    )


def _tool_file(name: str, call_id: str, target: str = "") -> AgentStreamEvent:
    return _event(
        AgentStreamEventType.TOOL_CALL_STARTED,
        {"tool_call_id": call_id, "name": name, "args": {"command": target} if target else {}},
    )


def _tool_done(call_id: str, status: str = "completed", result: str = "") -> AgentStreamEvent:
    return _event(
        AgentStreamEventType.TOOL_CALL_COMPLETED,
        {"tool_call_id": call_id, "status": status, "result": result},
    )


def _turn(
    *, status: SubagentTurnStatus = SubagentTurnStatus.TIMEOUT, salvage_digest=None
) -> SubagentTurn:
    from datetime import datetime, timezone

    return SubagentTurn(
        turn_id="subagent-turn-1",
        status=status,
        started_at=datetime.now(timezone.utc),
        completed_at=datetime.now(timezone.utc),
        timeout_seconds=2700,
        initial_timeout_seconds=2700,
        salvage=salvage_digest,
    )


def _record(*, retain_until=None, closed: bool = False) -> Subagent:
    from datetime import datetime, timezone

    return Subagent(
        id="sa-1",
        agent_type=AgentType.CODEX,
        cwd="/repo",
        name="codex subagent: x",
        created_at=datetime.now(timezone.utc),
        closed=closed,
        retain_until=retain_until,
    )


def test_digest_pairs_tool_calls_and_reports_failures() -> None:
    digest = build_salvage_digest(
        [
            _tool_file("exec_command", "c1", "pytest -q tests/a.py"),
            _tool_done("c1", result="12 passed"),
            _tool_file("apply_patch", "c2"),
            _tool_done("c2", status="failed", result="patch rejected"),
        ]
    )
    assert digest.tool_calls_total == 2
    assert digest.tool_calls_failed == 1
    steps = [(step.name, step.status) for step in digest.recent_tools]
    assert steps[-2:] == [("exec_command", "completed"), ("apply_patch", "failed")]
    assert "12 passed" in digest.recent_tools[-2].preview
    rendered = render_salvage(digest)
    assert "2 tool call(s)" in rendered
    assert "1 failed" in rendered
    assert "patch rejected" in rendered


def test_digest_keeps_only_the_bounded_tail_of_steps_and_text() -> None:
    events: List[AgentStreamEvent] = [
        _tool_file(f"tool-{index}", f"c{index}") for index in range(12)
    ]
    for index in range(12):
        events.append(_tool_done(f"c{index}", result=f"result-{index}"))
    events.append(
        _event(AgentStreamEventType.TEXT_DELTA, {"text": "x" * (MAX_ASSISTANT_TEXT_CHARS * 3)})
    )
    digest = build_salvage_digest(events)
    assert len(digest.recent_tools) == SUBAGENT_SALVAGE_MAX_STEPS
    assert digest.recent_tools[-1].name == "tool-11"
    assert (digest.last_assistant_text or "").endswith("x")
    assert len(digest.last_assistant_text or "") <= MAX_ASSISTANT_TEXT_CHARS


def test_digest_reports_a_tool_still_running_as_in_flight() -> None:
    digest = build_salvage_digest([_tool_file("exec_command", "c1", "pytest -q tests/b.py")])
    assert digest.tool_calls_total == 1
    assert len(digest.inflight_tools) == 1
    assert digest.inflight_tools[0].status == "running"
    assert "pytest -q tests/b.py" in digest.inflight_tools[0].target
    assert "In flight at timeout" in render_salvage(digest)


def test_digest_never_scans_more_than_its_event_budget() -> None:
    events = [
        _event(AgentStreamEventType.THINKING_DELTA, {"text": "step"})
        for _ in range(MAX_EVENTS + 50)
    ]
    digest = build_salvage_digest(events)
    assert digest.stream_events_read == MAX_EVENTS


def test_digest_survives_provider_specific_payload_shapes() -> None:
    digest = build_salvage_digest(
        [
            _event(
                AgentStreamEventType.TOOL_CALL_STARTED, {"name": "shell", "input": {"cmd": "ls"}}
            ),
            _event(AgentStreamEventType.TOOL_CALL_COMPLETED, {"output": "a b c"}),
            _event(AgentStreamEventType.ERROR, {"message": "provider stream ended"}),
            _event(AgentStreamEventType.STATUS, {"provider_status": "queued"}),
        ]
    )
    assert digest.tool_calls_total == 1
    assert any("provider stream ended" in note for note in digest.notes)
    assert "a b c" in render_salvage(digest)


def test_render_is_bounded_in_total() -> None:
    events = [_tool_file("exec_command", f"c{index}", "y" * 500) for index in range(40)]
    rendered = render_salvage(build_salvage_digest(events))
    assert rendered.startswith("Progress recovered at timeout:")
    assert len(rendered) < SUBAGENT_SALVAGE_ERROR_MAX_CHARS
    # Distinct tool names survive; identical ones collapse to the bounded tail.
    assert "exec_command" in rendered


def test_parse_workspace_porcelain_bounds_paths_and_counts() -> None:
    output = "## feat/x...origin/feat/x\n M a.py\n M b.py\n?? new.txt\n"
    state = parse_workspace_porcelain(output)
    assert state.branch == "feat/x"
    assert state.dirty_count == 2
    assert state.dirty_files == ["M a.py", "M b.py"]
    assert state.untracked_count == 1
    rendered = render_salvage(
        SubagentSalvageDigest(git_state=state, tool_calls_total=1, stream_events_read=1)
    )
    assert "feat/x" in rendered
    assert "Uncommitted work: 2 changed, 1 untracked" in rendered


def test_parse_workspace_porcelain_handles_detached_head() -> None:
    state = parse_workspace_porcelain("## HEAD (no branch)\nM  a.py\n")
    assert state.detached is True
    assert state.branch is None
    assert state.dirty_count == 1


def test_probe_workspace_skips_missing_and_non_git_directories(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert probe_workspace(str(plain)) is None
    assert probe_workspace(str(tmp_path / "missing")) is None


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.test",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.test",
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "HOME": str(cwd.parent),
        },
    )


def test_probe_workspace_reports_branch_commit_and_dirty_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "feat/x")
    (repo / "a.py").write_text("one\n")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-m", "fix: first commit")
    (repo / "a.py").write_text("two\n")
    (repo / "new.txt").write_text("n\n")
    state = probe_workspace(str(repo))
    assert state is not None
    assert state.branch == "feat/x"
    assert "first commit" in (state.head_commit or "")
    assert state.dirty_count == 1
    assert state.untracked_count == 1
    assert state.dirty_files == ["M a.py"]


class _FakeStore:
    def __init__(self, events: List[AgentStreamEvent], *, delay: float = 0.0) -> None:
        self.events = events
        self.delay = delay
        self.calls: List[str] = []

    def iter_events(self, *args: Any, turn_id: Optional[str] = None, **kwargs: Any):
        self.calls.append(turn_id or "")
        if self.delay:
            import time

            time.sleep(self.delay)
        return iter([event for event in self.events if event.turn_id == turn_id])


async def _collect(**kwargs: Any) -> SubagentSalvageDigest:
    return await collect_salvage(**kwargs)


async def test_collect_salvage_reads_only_the_given_turns(tmp_path: Path) -> None:
    store = _FakeStore(
        [
            _tool_file("exec_command", "c1", "pytest -q"),
            _event(AgentStreamEventType.TEXT_DELTA, {"text": "merged all files"}, turn_id="other"),
        ]
    )
    digest = await _collect(store=store, turn_ids=["subagent-turn-1"], cwd=str(tmp_path))
    assert digest.tool_calls_total == 1
    assert "other" not in store.calls
    assert "merged all files" not in render_salvage(digest)


async def test_collect_salvage_reports_a_store_that_times_out(tmp_path: Path) -> None:
    store = _FakeStore([_event(AgentStreamEventType.TEXT_DELTA, {"text": "hi"})], delay=0.4)
    digest = await _collect(
        store=store,
        turn_ids=["subagent-turn-1"],
        cwd=str(tmp_path),
        stream_timeout_seconds=0.05,
    )
    assert any("took too long" in note for note in digest.notes)


async def test_collect_salvage_without_any_source_still_returns_a_digest(tmp_path: Path) -> None:
    digest = await _collect(store=None, turn_ids=[], cwd=str(tmp_path))
    assert digest.tool_calls_total == 0
    assert any("not readable" in note for note in digest.notes)
    assert "Progress recovered at timeout:" in render_salvage(digest)


async def test_collect_salvage_includes_git_standings(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "work")
    (repo / "a.py").write_text("first\n")
    _git(repo, "add", "a.py")
    (repo / "a.py").write_text("dirty\n")
    digest = await _collect(
        store=_FakeStore([_tool_file("exec_command", "c1", "make test")]),
        turn_ids=["subagent-turn-1"],
        cwd=str(repo),
    )
    rendered = render_salvage(digest)
    assert "Working directory:" in rendered
    assert "work" in rendered
    assert "Uncommitted work: 1 changed" in rendered


async def test_collect_salvage_notes_a_stream_failure_but_still_probes_git(
    tmp_path: Path,
) -> None:
    class Broken(_FakeStore):
        def iter_events(self, *args: Any, **kwargs: Any):
            raise RuntimeError("store gone")

    digest = await _collect(store=Broken([]), turn_ids=["t"], cwd=str(tmp_path))
    assert any("could not be read" in note for note in digest.notes)


def test_timeout_error_carries_budget_salvage_and_resume_hint() -> None:
    from datetime import datetime, timedelta, timezone

    digest = build_salvage_digest([_tool_file("exec_command", "c1", "pytest -q")])
    turn = _turn(salvage_digest=digest)
    record = _record(retain_until=datetime.now(timezone.utc) + timedelta(minutes=30))
    error = format_timeout_error(record, turn)
    assert error.startswith("No final answer within 45m")
    assert "Progress recovered at timeout:" in error
    assert "claude-hub agent send sa-1" in error
    assert len(error) <= SUBAGENT_SALVAGE_ERROR_MAX_CHARS


def test_timeout_error_reports_renewal_in_the_first_line() -> None:
    from datetime import datetime, timezone

    turn = _turn()
    turn.timeout_seconds = 5400
    turn.renewal_count = 2
    error = format_timeout_error(_record(), turn)
    first = error.splitlines()[0]
    assert "No final answer within 1h30m" in first
    assert "renewed 2x" in first


def test_timeout_error_without_retention_has_no_resume_hint() -> None:
    error = format_timeout_error(_record(), _turn())
    assert "agent send" not in error
