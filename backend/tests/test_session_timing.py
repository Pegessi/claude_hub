"""Unit, API, and CLI tests for Agent execution timing & system bottleneck analytics."""

from __future__ import annotations

import importlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from click.testing import CliRunner
from fastapi import FastAPI

from claude_hub.api.timing import router as timing_router
from claude_hub.auth.dependencies import get_current_user
from claude_hub.cli.main import cli
from claude_hub.models import (
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
    SessionTimingReport,
    TaskTimingReport,
    TimingOverviewReport,
    User,
)
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.local_storage import storage_location, write_document
from claude_hub.services.session_timing import (
    _STREAM_PARSED_CACHE,
    analyze_session_timing_sync,
    analyze_task_timing_sync,
    analyze_timing_overview_sync,
)
from claude_hub.services.session_timing_diagnosis import (
    format_duration_ms,
    render_overview_html,
    render_overview_markdown,
    render_session_html,
    render_session_markdown,
)


def _ev(
    seq: int,
    base_dt: datetime,
    offset_ms: int,
    etype: AgentStreamEventType,
    *,
    session_id: str = "terminal-tab-tab-1",
    tab_id: str = "tab-1",
    agent_type: AgentType = AgentType.MASO,
    turn_id: str | None = "turn-1",
    call_id: str | None = None,
    payload: Dict[str, Any] | None = None,
) -> AgentStreamEvent:
    return AgentStreamEvent(
        stream_sequence=seq,
        session_id=session_id,
        tab_id=tab_id,
        agent_type=agent_type,
        type=etype,
        run_epoch=1,
        turn_id=turn_id,
        call_id=call_id,
        payload=payload or {},
        created_at=base_dt + timedelta(milliseconds=offset_ms),
    )


async def _append_events(store: AgentStreamStore, events: List[AgentStreamEvent]) -> None:
    for ev in events:
        await store.append(ev)


def _assert_mece_invariants(phases: Any) -> None:
    assert phases.llm_total_ms == phases.llm_wait_ms + phases.llm_thinking_ms + phases.llm_output_ms
    assert (
        phases.tool_total_ms == phases.tool_shell_ms + phases.tool_file_ms + phases.tool_external_ms
    )
    assert phases.agent_active_ms == (
        phases.llm_total_ms
        + phases.tool_total_ms
        + phases.subagent_wait_ms
        + phases.context_condense_ms
        + phases.retry_reconnect_ms
        + phases.unattributed_overhead_ms
    )
    assert phases.turn_wall_ms == phases.agent_active_ms + phases.human_approval_wait_ms


@pytest.mark.asyncio
async def test_session_timing_mece_breakdown_with_tools_approval_condense_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _STREAM_PARSED_CACHE.clear()
    hub_home = tmp_path / "hub"
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(hub_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(hub_home / "workspaces"))
    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", hub_home / "workspaces")

    t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
    store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-1")

    # Turn 1 (30_000ms wall):
    # 0..3000ms: LLM wait (TTFT = 3000ms)
    # 3000..7000ms: LLM thinking (4000ms)
    # 7000..12000ms: parallel tools: exec (7000..12000 = 5000ms) & Read (7500..9500 = 2000ms, failed)
    #   -> wall tool_shell_ms = 5000ms, tool_cumulative_ms = 7000ms (1.40x parallel), tool_failed_ms = 2000ms
    # 12000..14000ms: Context condensing (2000ms)
    # 14000..15500ms: Reconnecting (1500ms)
    # 15500..17500ms: LLM step 2 wait (2000ms) -> AskUserQuestion starts at 17500
    # 17500..25500ms: AskUserQuestion human approval wait (8000ms, excluded from agent_active_ms!)
    # 25500..27000ms: LLM step 3 wait (1500ms) -> text_delta at 27000
    # 27000..30000ms: LLM output (3000ms) -> turn_completed at 30000
    # Plus native subagent thread event during tool window and one turnless event that must be skipped!
    events = [
        _ev(
            0,
            t0,
            0,
            AgentStreamEventType.STATUS,
            turn_id=None,
            payload={"text": "snapshot"},
        ),
        _ev(
            1,
            t0,
            0,
            AgentStreamEventType.TURN_STARTED,
            payload={"mode": "default", "metadata": {"origin": "web"}},
        ),
        _ev(
            2,
            t0,
            3000,
            AgentStreamEventType.THINKING_DELTA,
            payload={"text": "planning..."},
        ),
        _ev(
            3,
            t0,
            5000,
            AgentStreamEventType.THINKING_DELTA,
            payload={"text": "still thinking"},
        ),
        _ev(
            4,
            t0,
            7000,
            AgentStreamEventType.TOOL_CALL_STARTED,
            call_id="c-exec",
            payload={"name": "exec"},
        ),
        _ev(
            5,
            t0,
            7500,
            AgentStreamEventType.TOOL_CALL_STARTED,
            call_id="c-read",
            payload={"name": "Read"},
        ),
        _ev(
            6,
            t0,
            8000,
            AgentStreamEventType.THINKING_DELTA,
            payload={"text": "child work", "subagent_thread": "child-1"},
        ),
        _ev(
            7,
            t0,
            9500,
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            call_id="c-read",
            payload={"name": "Read", "status": "failed"},
        ),
        _ev(
            8,
            t0,
            11000,
            AgentStreamEventType.THINKING_DELTA,
            payload={"text": "child done", "subagent_thread": "child-1"},
        ),
        _ev(
            9,
            t0,
            12000,
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            call_id="c-exec",
            payload={"name": "exec", "status": "completed"},
        ),
        _ev(
            10,
            t0,
            12000,
            AgentStreamEventType.STATUS,
            payload={"text": "Condensing context…"},
        ),
        _ev(
            11,
            t0,
            14000,
            AgentStreamEventType.STATUS,
            payload={"text": "Context condensed"},
        ),
        _ev(
            12,
            t0,
            14000,
            AgentStreamEventType.STATUS,
            payload={"text": "Cursor reconnecting (attempt 1)"},
        ),
        _ev(
            13,
            t0,
            15500,
            AgentStreamEventType.STATUS,
            payload={"text": "Cursor connection restored"},
        ),
        _ev(
            14,
            t0,
            17500,
            AgentStreamEventType.TOOL_CALL_STARTED,
            call_id="c-ask",
            payload={"name": "AskUserQuestion"},
        ),
        _ev(
            15,
            t0,
            25500,
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            call_id="c-ask",
            payload={"name": "AskUserQuestion", "status": "completed"},
        ),
        _ev(16, t0, 27000, AgentStreamEventType.TEXT_DELTA, payload={"text": "Done!"}),
        _ev(
            17,
            t0,
            30000,
            AgentStreamEventType.TURN_COMPLETED,
            payload={
                "status": "completed",
                "model": "gpt-6-astra",
                "usage": {
                    "input_tokens": 10000,
                    "cached_tokens": 2000,
                    "output_tokens": 600,
                },
            },
        ),
    ]
    await _append_events(store, events)

    write_document(
        hub_home / "tabs.json",
        {
            "tabs": {
                "tab-1": {
                    "id": "tab-1",
                    "name": "Perf Investigation",
                    "agent_type": "maso",
                }
            }
        },
    )

    report = analyze_session_timing_sync("tab-1")
    assert report.title == "Perf Investigation"
    assert report.turns_total == 1
    assert report.completed_turns == 1
    assert report.data_quality.turnless_events_skipped == 1

    p = report.phases
    _assert_mece_invariants(p)
    assert p.turn_wall_ms == 30000
    assert p.human_approval_wait_ms == 8000
    assert p.agent_active_ms == 22000
    assert p.llm_wait_ms == 3000 + 2000 + 1500
    assert p.llm_thinking_ms == 4000
    assert p.llm_output_ms == 3000
    assert p.tool_shell_ms == 5000
    assert p.tool_cumulative_ms == 7000
    assert p.tool_failed_ms == 2000
    assert p.context_condense_ms == 2000
    assert p.retry_reconnect_ms == 1500
    assert report.tool_parallelism == 1.4
    assert report.ttft.p50_ms == 3000
    assert report.total_llm_steps == 3
    assert report.total_approval_count == 1
    assert report.total_condense_count == 1
    assert report.total_reconnect_attempts == 1
    assert len(report.child_subagents) == 1
    assert report.child_subagents[0].kind == "native_subthread"
    assert report.child_subagents[0].agent_active_ms == 3000

    md = render_session_markdown(report)
    assert "Perf Investigation" in md
    assert "Agent Active Total (MECE)" in md
    html_doc = render_session_html(report)
    assert "<!doctype html>" in html_doc.lower()
    assert "Perf Investigation" in html_doc


@pytest.mark.asyncio
async def test_non_monotonic_clamping_quick_steer_rework_and_overview_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _STREAM_PARSED_CACHE.clear()
    hub_home = tmp_path / "hub"
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(hub_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(hub_home / "workspaces"))
    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", hub_home / "workspaces")

    t0 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
    store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-2")

    events = [
        # Turn 1: cancelled turn with a non-monotonic timestamp and an error
        _ev(
            0,
            t0,
            0,
            AgentStreamEventType.TURN_STARTED,
            session_id="terminal-tab-tab-2",
            tab_id="tab-2",
            agent_type=AgentType.CODEX,
            turn_id="t1",
            payload={"metadata": {"origin": "web"}},
        ),
        _ev(
            1,
            t0,
            4000,
            AgentStreamEventType.TEXT_DELTA,
            session_id="terminal-tab-tab-2",
            tab_id="tab-2",
            agent_type=AgentType.CODEX,
            turn_id="t1",
            payload={"text": "starting"},
        ),
        # Non-monotonic backwards timestamp (3500 < 4000 -> must clamp to 4000!)
        _ev(
            2,
            t0,
            3500,
            AgentStreamEventType.ERROR,
            session_id="terminal-tab-tab-2",
            tab_id="tab-2",
            agent_type=AgentType.CODEX,
            turn_id="t1",
            payload={"message": "HTTP 429 rate limited"},
        ),
        _ev(
            3,
            t0,
            10000,
            AgentStreamEventType.TURN_COMPLETED,
            session_id="terminal-tab-tab-2",
            tab_id="tab-2",
            agent_type=AgentType.CODEX,
            turn_id="t1",
            payload={"status": "cancelled", "model": "gpt-6.1-sol"},
        ),
        # Turn 2: quick steer follow-up 800ms after cancel
        _ev(
            4,
            t0,
            10800,
            AgentStreamEventType.TURN_STARTED,
            session_id="terminal-tab-tab-2",
            tab_id="tab-2",
            agent_type=AgentType.CODEX,
            turn_id="t2",
            payload={"metadata": {"origin": "web"}},
        ),
        _ev(
            5,
            t0,
            15800,
            AgentStreamEventType.TOOL_CALL_STARTED,
            session_id="terminal-tab-tab-2",
            tab_id="tab-2",
            agent_type=AgentType.CODEX,
            turn_id="t2",
            call_id="bash-1",
            payload={"name": "exec_command"},
        ),
        _ev(
            6,
            t0,
            25800,
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            session_id="terminal-tab-tab-2",
            tab_id="tab-2",
            agent_type=AgentType.CODEX,
            turn_id="t2",
            call_id="bash-1",
            payload={"name": "exec_command", "status": "completed"},
        ),
        _ev(
            7,
            t0,
            28800,
            AgentStreamEventType.TEXT_DELTA,
            session_id="terminal-tab-tab-2",
            tab_id="tab-2",
            agent_type=AgentType.CODEX,
            turn_id="t2",
            payload={"text": "fixed"},
        ),
        _ev(
            8,
            t0,
            30800,
            AgentStreamEventType.TURN_COMPLETED,
            session_id="terminal-tab-tab-2",
            tab_id="tab-2",
            agent_type=AgentType.CODEX,
            turn_id="t2",
            payload={
                "status": "completed",
                "model": "gpt-6.1-sol",
                "usage": {
                    "input_tokens": 20000,
                    "cached_tokens": 16000,
                    "output_tokens": 400,
                },
            },
        ),
        # Turn 3: automated scheduled turn (excluded when include_automated=False)
        _ev(
            9,
            t0,
            40000,
            AgentStreamEventType.TURN_STARTED,
            session_id="terminal-tab-tab-2",
            tab_id="tab-2",
            agent_type=AgentType.CODEX,
            turn_id="t3",
            payload={"metadata": {"origin": "scheduled_task"}},
        ),
        _ev(
            10,
            t0,
            52000,
            AgentStreamEventType.TURN_COMPLETED,
            session_id="terminal-tab-tab-2",
            tab_id="tab-2",
            agent_type=AgentType.CODEX,
            turn_id="t3",
            payload={"status": "completed", "model": "gpt-6.1-sol"},
        ),
    ]
    await _append_events(store, events)

    sess = analyze_session_timing_sync("tab-2")
    assert sess.data_quality.non_monotonic_timestamps_clamped == 1
    _assert_mece_invariants(sess.phases)
    assert sess.turns[0].status == "cancelled"
    assert "superseded_by_quick_steer" in sess.turns[0].rework_reasons
    assert sess.turns[1].gap_kind == "quick_steer"
    assert sess.phases.rework_agent_ms == 10000  # turn 1 cancelled (10s), never double-counted
    assert any(b.code == "turn_rework_waste" for b in sess.bottlenecks)
    assert all(r.requires_human_confirmation for r in sess.recommendations)

    # Overview default excludes automated turn t3
    ov_human = analyze_timing_overview_sync(
        time_range="7d", as_of_date="2026-12-08", tz="UTC", include_automated=False
    )
    assert ov_human.turns_total == 2
    assert ov_human.top_tools and ov_human.top_tools[0].name == "exec_command"
    assert ov_human.top_tools[0].total_ms == 10000
    _assert_mece_invariants(ov_human.phases)

    ov_all = analyze_timing_overview_sync(
        time_range="7d", as_of_date="2026-12-08", tz="UTC", include_automated=True
    )
    assert ov_all.turns_total == 3
    assert "Overview" in render_overview_markdown(ov_all)
    assert "<!doctype html>" in render_overview_html(ov_all).lower()


@pytest.mark.asyncio
async def test_task_timing_api_routes_and_cli_readonly_db_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _STREAM_PARSED_CACHE.clear()
    hub_home = tmp_path / "hub"
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(hub_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(hub_home / "workspaces"))
    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", hub_home / "workspaces")

    t0 = datetime(2026, 12, 8, 14, 0, 0, tzinfo=timezone.utc)
    ws_id = "ws-demo"
    worker_sid = "ws-demo-agent-1"
    reviewer_sid = "ws-demo-reviewer-1"

    w_store = AgentStreamStore(ws_id, worker_sid)
    r_store = AgentStreamStore(ws_id, reviewer_sid)

    await _append_events(
        w_store,
        [
            _ev(
                0,
                t0,
                0,
                AgentStreamEventType.TURN_STARTED,
                session_id=worker_sid,
                tab_id="wt-1",
                agent_type=AgentType.CLAUDE,
                turn_id="w-turn-1",
                payload={"metadata": {"origin": "workspace"}},
            ),
            _ev(
                1,
                t0,
                5000,
                AgentStreamEventType.TOOL_CALL_STARTED,
                session_id=worker_sid,
                tab_id="wt-1",
                agent_type=AgentType.CLAUDE,
                turn_id="w-turn-1",
                call_id="w-bash",
                payload={"name": "Bash"},
            ),
            _ev(
                2,
                t0,
                15000,
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                session_id=worker_sid,
                tab_id="wt-1",
                agent_type=AgentType.CLAUDE,
                turn_id="w-turn-1",
                call_id="w-bash",
                payload={"name": "Bash", "status": "completed"},
            ),
            _ev(
                3,
                t0,
                20000,
                AgentStreamEventType.TURN_COMPLETED,
                session_id=worker_sid,
                tab_id="wt-1",
                agent_type=AgentType.CLAUDE,
                turn_id="w-turn-1",
                payload={"status": "completed", "model": "claude-opus-4-6"},
            ),
        ],
    )
    await _append_events(
        r_store,
        [
            _ev(
                0,
                t0,
                25000,
                AgentStreamEventType.TURN_STARTED,
                session_id=reviewer_sid,
                tab_id="rt-1",
                agent_type=AgentType.CODEX,
                turn_id="r-turn-1",
                payload={"metadata": {"origin": "workspace"}},
            ),
            _ev(
                1,
                t0,
                31000,
                AgentStreamEventType.TURN_COMPLETED,
                session_id=reviewer_sid,
                tab_id="rt-1",
                agent_type=AgentType.CODEX,
                turn_id="r-turn-1",
                payload={"status": "completed"},
            ),
        ],
    )

    write_document(
        hub_home / "workspaces" / ws_id / "state.json",
        {
            "workspace": {"id": ws_id, "name": "Demo Repo", "path": str(tmp_path)},
            "sessions": {
                worker_sid: {
                    "id": worker_sid,
                    "workspace_id": ws_id,
                    "name": "Worker 1",
                },
                reviewer_sid: {
                    "id": reviewer_sid,
                    "workspace_id": ws_id,
                    "name": "Reviewer 1",
                },
            },
            "tasks": {
                "task-123": {
                    "id": "task-123",
                    "workspace_id": ws_id,
                    "title": "Add timing analyzer",
                    "status": "done",
                    "session_id": worker_sid,
                    "review_session_id": reviewer_sid,
                    "review_cycle": 1,
                    "created_at": (t0 - timedelta(seconds=10)).isoformat(),
                    "queued_at": (t0 - timedelta(seconds=10)).isoformat(),
                    "started_at": t0.isoformat(),
                    "review_requested_at": (t0 + timedelta(seconds=21)).isoformat(),
                    "review_completed_at": (t0 + timedelta(seconds=32)).isoformat(),
                    "human_acceptance_requested_at": (t0 + timedelta(seconds=33)).isoformat(),
                    "human_accepted_at": (t0 + timedelta(seconds=153)).isoformat(),
                    "completed_at": (t0 + timedelta(seconds=153)).isoformat(),
                }
            },
        },
    )

    task_rep = analyze_task_timing_sync("task-123")
    assert task_rep.worker_turns == 1
    assert task_rep.reviewer_turns == 1
    assert task_rep.worker_phases.agent_active_ms == 20000
    assert task_rep.reviewer_phases.agent_active_ms == 6000
    assert task_rep.combined_phases.agent_active_ms == 26000
    assert task_rep.queue_wait_ms == 10000
    assert task_rep.review_wait_ms == 11000
    assert task_rep.human_acceptance_wait_ms == 120000
    assert task_rep.top_tools and task_rep.top_tools[0].name == "Bash"

    # Verify FastAPI routes (JSON + Markdown + 404)
    app = FastAPI()
    app.include_router(timing_router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="u1", name="Tester", email="tester@example.com"
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_ov = await client.get(
            "/api/timing/overview",
            params={
                "range": "7d",
                "as_of_date": "2026-12-08",
                "include_automated": "true",
            },
        )
        assert r_ov.status_code == 200
        parsed_ov = TimingOverviewReport.model_validate(r_ov.json())
        assert parsed_ov.turns_total == 2

        r_sess = await client.get(f"/api/timing/sessions/{worker_sid}")
        assert r_sess.status_code == 200
        parsed_s = SessionTimingReport.model_validate(r_sess.json())
        assert parsed_s.phases.agent_active_ms == 20000

        r_sess_md = await client.get(
            f"/api/timing/sessions/{worker_sid}", params={"format": "markdown"}
        )
        assert r_sess_md.status_code == 200
        assert "Agent Active Total (MECE)" in r_sess_md.text

        r_task = await client.get("/api/timing/tasks/task-123")
        assert r_task.status_code == 200
        parsed_t = TaskTimingReport.model_validate(r_task.json())
        assert parsed_t.combined_phases.agent_active_ms == 26000

        r_404 = await client.get("/api/timing/sessions/nonexistent-id")
        assert r_404.status_code == 404

    # Verify CLI in strict read-only --db-path mode (JSON, Markdown, HTML)
    db_file, _ = storage_location(hub_home / "tabs.json")
    assert db_file.is_file()
    stat_before = (db_file.stat().st_mtime_ns, db_file.stat().st_size)

    runner = CliRunner()
    html_file = tmp_path / "out" / "overview.html"
    res_ov = runner.invoke(
        cli,
        [
            "--json",
            "timing",
            "overview",
            "--range",
            "7d",
            "--as-of",
            "2026-12-08",
            "--include-automated",
            "--db-path",
            str(db_file),
            "--html",
            str(html_file),
        ],
    )
    assert res_ov.exit_code == 0, res_ov.output
    cli_payload = json.loads(res_ov.output)
    assert cli_payload["turns_total"] == 2
    assert html_file.is_file()
    assert "Claude Hub Agent Timing Overview" in html_file.read_text(encoding="utf-8")

    res_sess = runner.invoke(
        cli,
        ["timing", "session", worker_sid, "--db-path", str(db_file)],
    )
    assert res_sess.exit_code == 0, res_sess.output
    assert "Session Timing & Bottleneck Report" in res_sess.output

    res_task = runner.invoke(
        cli,
        ["--json", "timing", "task", "task-123", "--db-path", str(db_file)],
    )
    assert res_task.exit_code == 0, res_task.output
    assert json.loads(res_task.output)["combined_phases"]["agent_active_ms"] == 26000

    # Strict read-only check: DB file unchanged
    stat_after = (db_file.stat().st_mtime_ns, db_file.stat().st_size)
    assert stat_after == stat_before


def test_format_duration_ms_boundaries() -> None:
    assert format_duration_ms(None) == "-"
    assert format_duration_ms(450) == "450ms"
    assert format_duration_ms(59_960) == "1m00.0s"
    assert format_duration_ms(119_970) == "2m00.0s"
    assert format_duration_ms(3_660_000) == "1h01m"


@pytest.mark.asyncio
async def test_explicit_approval_wait_survives_immediate_askquestion_tool_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _STREAM_PARSED_CACHE.clear()
    hub_home = tmp_path / "hub"
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(hub_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(hub_home / "workspaces"))
    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", hub_home / "workspaces")

    t0 = datetime(2026, 12, 8, 16, 0, 0, tzinfo=timezone.utc)
    store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-appr")
    await _append_events(
        store,
        [
            _ev(
                0,
                t0,
                0,
                AgentStreamEventType.TURN_STARTED,
                session_id="terminal-tab-tab-appr",
                tab_id="tab-appr",
                agent_type=AgentType.CURSOR,
                turn_id="ta-1",
                payload={"metadata": {"origin": "web"}},
            ),
            _ev(
                1,
                t0,
                2000,
                AgentStreamEventType.TOOL_CALL_STARTED,
                session_id="terminal-tab-tab-appr",
                tab_id="tab-appr",
                agent_type=AgentType.CURSOR,
                turn_id="ta-1",
                call_id="ask-1",
                payload={"name": "AskQuestion"},
            ),
            _ev(
                2,
                t0,
                2000,
                AgentStreamEventType.APPROVAL_REQUIRED,
                session_id="terminal-tab-tab-appr",
                tab_id="tab-appr",
                agent_type=AgentType.CURSOR,
                turn_id="ta-1",
                call_id="ask-1",
                payload={"tool_call_id": "ask-1", "kind": "ask_question"},
            ),
            # Cursor immediately closes the tool call as failed while approval remains pending!
            _ev(
                3,
                t0,
                2100,
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                session_id="terminal-tab-tab-appr",
                tab_id="tab-appr",
                agent_type=AgentType.CURSOR,
                turn_id="ta-1",
                call_id="ask-1",
                payload={"name": "AskQuestion", "status": "failed"},
            ),
            _ev(
                4,
                t0,
                62000,
                AgentStreamEventType.APPROVAL_RESOLVED,
                session_id="terminal-tab-tab-appr",
                tab_id="tab-appr",
                agent_type=AgentType.CURSOR,
                turn_id="ta-1",
                call_id="ask-1",
                payload={"tool_call_id": "ask-1"},
            ),
            _ev(
                5,
                t0,
                65000,
                AgentStreamEventType.TEXT_DELTA,
                session_id="terminal-tab-tab-appr",
                tab_id="tab-appr",
                agent_type=AgentType.CURSOR,
                turn_id="ta-1",
                payload={"text": "proceeding"},
            ),
            _ev(
                6,
                t0,
                67000,
                AgentStreamEventType.TURN_COMPLETED,
                session_id="terminal-tab-tab-appr",
                tab_id="tab-appr",
                agent_type=AgentType.CURSOR,
                turn_id="ta-1",
                payload={"status": "completed"},
            ),
        ],
    )

    rep = analyze_session_timing_sync("tab-appr")
    _assert_mece_invariants(rep.phases)
    assert rep.phases.human_approval_wait_ms == 60000
    assert rep.phases.agent_active_ms == 7000
    assert rep.phases.turn_wall_ms == 67000

    # Retroactive approval_resolved appended 5 hours AFTER turn_completed must NOT inflate turn duration!
    await store.append(
        _ev(
            7,
            t0,
            67000 + 5 * 3600 * 1000,
            AgentStreamEventType.APPROVAL_RESOLVED,
            session_id="terminal-tab-tab-appr",
            tab_id="tab-appr",
            agent_type=AgentType.CURSOR,
            turn_id="ta-1",
            call_id="ask-late",
            payload={"tool_call_id": "ask-late"},
        )
    )
    _STREAM_PARSED_CACHE.clear()
    rep_after = analyze_session_timing_sync("tab-appr")
    assert rep_after.phases.turn_wall_ms == 67000
    assert rep_after.phases.agent_active_ms == 7000


@pytest.mark.asyncio
async def test_forensic_insights_and_before_after_compare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify forensic root-cause detection and before-vs-after comparison guardrails."""
    _STREAM_PARSED_CACHE.clear()
    hub_home = tmp_path / "hub"
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(hub_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(hub_home / "workspaces"))
    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", hub_home / "workspaces")

    from claude_hub.services.session_timing_forensics import (
        analyze_forensic_insights_sync,
        compare_timing_windows_sync,
        render_comparison_markdown,
        render_insights_markdown,
    )

    store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-forensic")
    # Before window: 2026-11-28 (has 3 Glob 25s timeouts + 1 slow polling shell)
    t_before = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)
    # After window: 2026-12-05 (0 Glob timeouts, fast batching)
    t_after = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc)

    seq = 1
    # Before turn with 3 Glob timeouts & 1 slow sleep loop
    events_before = [
        _ev(
            seq,
            t_before,
            0,
            AgentStreamEventType.TURN_STARTED,
            session_id="terminal-tab-tab-forensic",
            tab_id="tab-forensic",
            agent_type=AgentType.CURSOR,
            turn_id="tb-1",
            payload={"metadata": {"origin": "web"}},
        )
    ]
    seq += 1
    offset = 2000
    for idx in range(3):
        events_before.append(
            _ev(
                seq,
                t_before,
                offset,
                AgentStreamEventType.TOOL_CALL_STARTED,
                session_id="terminal-tab-tab-forensic",
                tab_id="tab-forensic",
                agent_type=AgentType.CURSOR,
                turn_id="tb-1",
                call_id=f"glob-{idx}",
                payload={"name": "Glob", "args": {"glob_pattern": "*d2mix*"}},
            )
        )
        seq += 1
        offset += 25000
        events_before.append(
            _ev(
                seq,
                t_before,
                offset,
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                session_id="terminal-tab-tab-forensic",
                tab_id="tab-forensic",
                agent_type=AgentType.CURSOR,
                turn_id="tb-1",
                call_id=f"glob-{idx}",
                payload={
                    "name": "Glob",
                    "status": "failed",
                    "result": "Timed out after 25s",
                },
            )
        )
        seq += 1
        offset += 1000
    # Add 320s sync polling command so polling playbook also triggers
    events_before.append(
        _ev(
            seq,
            t_before,
            offset,
            AgentStreamEventType.TOOL_CALL_STARTED,
            session_id="terminal-tab-tab-forensic",
            tab_id="tab-forensic",
            agent_type=AgentType.CURSOR,
            turn_id="tb-1",
            call_id="poll-1",
            payload={
                "name": "Shell",
                "args": {"command": "while true; do sleep 30; done"},
            },
        )
    )
    seq += 1
    offset += 320000
    events_before.append(
        _ev(
            seq,
            t_before,
            offset,
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            session_id="terminal-tab-tab-forensic",
            tab_id="tab-forensic",
            agent_type=AgentType.CURSOR,
            turn_id="tb-1",
            call_id="poll-1",
            payload={"name": "Shell", "status": "completed", "result": "done"},
        )
    )
    seq += 1
    events_before.append(
        _ev(
            seq,
            t_before,
            offset + 1000,
            AgentStreamEventType.TURN_COMPLETED,
            session_id="terminal-tab-tab-forensic",
            tab_id="tab-forensic",
            agent_type=AgentType.CURSOR,
            turn_id="tb-1",
            payload={"status": "completed"},
        )
    )
    seq += 1

    # After turn: fast clean tool call (no timeout, no polling)
    events_after = [
        _ev(
            seq,
            t_after,
            0,
            AgentStreamEventType.TURN_STARTED,
            session_id="terminal-tab-tab-forensic",
            tab_id="tab-forensic",
            agent_type=AgentType.CURSOR,
            turn_id="ta-1",
            payload={"metadata": {"origin": "web"}},
        ),
        _ev(
            seq + 1,
            t_after,
            1000,
            AgentStreamEventType.TOOL_CALL_STARTED,
            session_id="terminal-tab-tab-forensic",
            tab_id="tab-forensic",
            agent_type=AgentType.CURSOR,
            turn_id="ta-1",
            call_id="ok-1",
            payload={"name": "Glob", "args": {"glob_pattern": "llmserver/*.py"}},
        ),
        _ev(
            seq + 2,
            t_after,
            1500,
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            session_id="terminal-tab-tab-forensic",
            tab_id="tab-forensic",
            agent_type=AgentType.CURSOR,
            turn_id="ta-1",
            call_id="ok-1",
            payload={"name": "Glob", "status": "completed", "result": "a.py"},
        ),
        _ev(
            seq + 3,
            t_after,
            2500,
            AgentStreamEventType.TURN_COMPLETED,
            session_id="terminal-tab-tab-forensic",
            tab_id="tab-forensic",
            agent_type=AgentType.CURSOR,
            turn_id="ta-1",
            payload={"status": "completed"},
        ),
    ]
    await _append_events(store, events_before + events_after)

    # 1. Insights on Before window must detect both search timeouts & sync polling
    ins_before = analyze_forensic_insights_sync(
        time_range="all",
        start_date="2026-11-26",
        end_date="2026-12-01",
        tz="UTC",
    )
    assert ins_before.kpis.search_timeouts == 3
    assert ins_before.kpis.sync_polling_calls == 1
    assert ins_before.kpis.sync_polling_ms == 320000
    pb_ids = {p.id for p in ins_before.playbooks}
    assert "add-rgignore-cursorignore" in pb_ids
    assert "replace-sync-polling-with-async" in pb_ids
    assert "Glob / Grep" in render_insights_markdown(
        ins_before
    ) or "25s" in render_insights_markdown(ins_before)

    # 2. Default min_turns_guardrail=20 protects against small-sample false claims
    cmp_guarded = compare_timing_windows_sync(
        before_start="2026-11-26",
        before_end="2026-12-01",
        after_start="2026-12-02",
        after_end="2026-12-08",
        tz="UTC",
        min_turns_guardrail=20,
    )
    assert cmp_guarded.sample_sufficient is False
    assert cmp_guarded.overall_verdict == "insufficient_data"

    # 3. With 1 session, default min_sessions_guardrail=10 still blocks premature claims;
    #    setting both guardrails=1 verifies forensic deltas while session-clustered CIs remain honest.
    cmp_verified = compare_timing_windows_sync(
        before_start="2026-11-26",
        before_end="2026-12-01",
        after_start="2026-12-02",
        after_end="2026-12-08",
        tz="UTC",
        min_turns_guardrail=1,
        min_sessions_guardrail=1,
    )
    assert cmp_verified.sample_sufficient is True
    assert cmp_verified.overall_verdict == "neutral"  # 1 cluster cannot yield 95% CI < 0
    by_key = {d.key: d for d in cmp_verified.forensic_deltas}
    assert by_key["search_timeouts"].before == 3.0
    assert by_key["search_timeouts"].after == 0.0
    assert by_key["search_timeouts"].verdict == "improved"
    assert by_key["sync_polling_ms_per_turn"].verdict == "improved"
    md = render_comparison_markdown(cmp_verified)
    assert "Glob/Grep 25s Timeouts" in md and "Provider Mix TVD" in md


def test_timing_insights_and_compare_api_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify HTTP routes /api/timing/insights and /api/timing/compare + CLI subcommands."""
    _STREAM_PARSED_CACHE.clear()
    hub_home = tmp_path / "hub"
    hub_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(hub_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(hub_home / "workspaces"))
    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", hub_home / "workspaces")

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from claude_hub.api.timing import router as timing_router
    from claude_hub.auth.dependencies import get_current_user
    from claude_hub.cli.main import cli as hub_cli
    from claude_hub.models import User

    app = FastAPI()
    app.include_router(timing_router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="u1", name="Tester", email="tester@example.com"
    )
    client = TestClient(app)

    r_ins = client.get("/api/timing/insights?range=7d")
    assert r_ins.status_code == 200
    assert r_ins.json()["schema_version"] == "1.0"

    r_cmp = client.get("/api/timing/compare?days=7&min_turns_guardrail=5")
    assert r_cmp.status_code == 200
    assert r_cmp.json()["overall_verdict"] == "insufficient_data"

    # CLI direct --db-path smoke check (empty db works cleanly)
    db_file = hub_home / "storage.sqlite3"
    if not db_file.exists():
        import sqlite3

        sqlite3.connect(db_file).close()
    runner = CliRunner()
    res_i = runner.invoke(
        hub_cli,
        ["--json", "timing", "insights", "--range", "7d", "--db-path", str(db_file)],
    )
    assert res_i.exit_code == 0, res_i.output
    assert json.loads(res_i.output)["schema_version"] == "1.0"

    res_c = runner.invoke(
        hub_cli,
        ["--json", "timing", "compare", "--days", "7", "--db-path", str(db_file)],
    )
    assert res_c.exit_code == 0, res_c.output
    assert json.loads(res_c.output)["overall_verdict"] == "insufficient_data"


def test_session_clustered_bootstrap_and_mix_shift_guardrails() -> None:
    """Verify non-CLT clustered bootstrap blocks noisy/confounded A/A swings & detects real wins."""
    from claude_hub.services.session_timing_stats import (
        ClusteredObservation,
        build_clustered_metric_delta,
        compute_provider_tvd,
    )

    # 1. Heavy-tailed noisy A/A split across 12 sessions each: must stay neutral (no false positive)
    b_noisy = [
        ClusteredObservation(f"sb-{i}", float(v))
        for i, v in enumerate([12, 18, 25, 31, 40, 55, 70, 90, 120, 210, 450, 900])
    ]
    a_noisy = [
        ClusteredObservation(f"sa-{i}", float(v))
        for i, v in enumerate([15, 19, 22, 35, 42, 60, 80, 95, 110, 260, 500, 1100])
    ]
    d_noisy = build_clustered_metric_delta(
        key="per_step",
        label="Per-step",
        unit="ms",
        higher_is_better=False,
        before_obs=b_noisy,
        after_obs=a_noisy,
        sample_sufficient=True,
        confounded=False,
        log_transform=True,
    )
    assert d_noisy.verdict == "neutral"
    assert d_noisy.ci_low is not None and d_noisy.ci_high is not None
    assert d_noisy.ci_low <= 0.0 <= d_noisy.ci_high

    # 2. Consistent ~35% per-step speedup across 15 independent sessions -> improved with CI < 0
    b_true = [ClusteredObservation(f"sb-{i}", 30000.0 + (i % 5) * 1500.0) for i in range(15)]
    a_true = [ClusteredObservation(f"sa-{i}", 19500.0 + (i % 5) * 1000.0) for i in range(15)]
    d_win = build_clustered_metric_delta(
        key="per_step",
        label="Per-step",
        unit="ms",
        higher_is_better=False,
        before_obs=b_true,
        after_obs=a_true,
        sample_sufficient=True,
        confounded=False,
        log_transform=True,
    )
    assert d_win.verdict == "improved"
    assert d_win.ci_high is not None and d_win.ci_high < 0.0
    assert d_win.p_value is not None and d_win.p_value < 0.05

    # 3. Same speedup under provider mix shift (confounded=True) -> must mark confounded
    assert (
        compute_provider_tvd({"maso": 0.99, "cursor": 0.01}, {"maso": 0.60, "cursor": 0.40}) > 0.35
    )
    d_conf = build_clustered_metric_delta(
        key="per_step",
        label="Per-step",
        unit="ms",
        higher_is_better=False,
        before_obs=b_true,
        after_obs=a_true,
        sample_sufficient=True,
        confounded=True,
        log_transform=True,
    )
    assert d_conf.verdict == "confounded"


def test_paired_replay_pareto_verdicts_and_non_inferiority() -> None:
    """Verify Stage-1 paired replay catches Goodhart speedups (faster but lower quality) & proves Pareto wins."""
    from claude_hub.services.session_timing_stats import (
        PairedTaskTrials,
        TrialOutcome,
        evaluate_paired_replay,
        exact_mcnemar_p_value,
        unbiased_pass_at_k,
        unbiased_pass_pow_k,
    )

    # Exact pass@k vs pass^k sanity (n=4, c=3, k=3 -> pass@3=1.0, pass^3=0.25)
    assert unbiased_pass_at_k(4, 3, 3) == 1.0
    assert abs(unbiased_pass_pow_k(4, 3, 3) - 0.25) < 1e-9
    assert exact_mcnemar_p_value(0, 8) < 0.01

    # Case 1: True Pareto win — 10 paired tasks x K=3, 30% faster, quality unchanged (100% -> 100%)
    win_tasks = [
        PairedTaskTrials(
            task_id=f"t-{i}",
            category="bugfix",
            baseline=[TrialOutcome(passed=True, duration_ms=10000 + i * 500) for _ in range(3)],
            candidate=[TrialOutcome(passed=True, duration_ms=7000 + i * 350) for _ in range(3)],
        )
        for i in range(10)
    ]
    res_win = evaluate_paired_replay(win_tasks, k_consistency=3, min_tasks=5)
    assert res_win["verdict"] == "pareto_win"
    assert res_win["quality"]["non_inferior"] is True
    assert res_win["efficiency"]["hodges_lehmann_duration_pct"] < -0.25
    assert res_win["efficiency"]["wilcoxon_p"] < 0.01

    # Case 2: Goodhart trap — 40% faster, but pass^1 drops from 100% -> 60% -> MUST BLOCK!
    goodhart_tasks = [
        PairedTaskTrials(
            task_id=f"t-{i}",
            category="bugfix",
            baseline=[TrialOutcome(passed=True, duration_ms=10000 + i * 200) for _ in range(3)],
            candidate=[TrialOutcome(passed=(i < 6), duration_ms=6000 + i * 120) for _ in range(3)],
        )
        for i in range(10)
    ]
    res_bad = evaluate_paired_replay(goodhart_tasks, k_consistency=3, min_tasks=5)
    assert res_bad["verdict"] == "quality_regressed"
    assert res_bad["quality"]["non_inferior"] is False


def test_cross_review_regressions_automated_filter_window_cap_and_error_guards(
    tmp_path: Path,
) -> None:
    """Regression suite for P1/P2 findings: automated payload metadata, Before-window cap, canonical cwd, and empty-DB/bad-date 400/404."""
    import sqlite3 as _sql

    from claude_hub.services.local_storage import pack
    from claude_hub.services.session_timing import (
        analyze_session_timing_sync,
        analyze_timing_overview_sync,
    )
    from claude_hub.services.session_timing_forensics import analyze_forensic_insights_sync
    from claude_hub.services.session_timing_stats import (
        PairedTaskTrials,
        TrialOutcome,
        evaluate_paired_replay,
    )

    # 1. Empty SQLite file returns KeyError (404) instead of OperationalError (500), and invalid dates raise ValueError (400)
    empty_db = tmp_path / "empty.sqlite3"
    _sql.connect(empty_db).close()
    with pytest.raises(KeyError):
        analyze_session_timing_sync("missing-tab", db_path=empty_db)
    with pytest.raises(ValueError):
        analyze_timing_overview_sync(
            start_date="2026-12-10", end_date="2026-12-01", db_path=empty_db
        )
    with pytest.raises(ValueError):
        analyze_forensic_insights_sync(start_date="not-a-date", db_path=empty_db)

    # 2. Build a synthetic SQLite DB with:
    #    - 1 human session in Before window (2026-11-28) under /work/claude_hub_workspace
    #    - 1 automated scheduled_task turn in Chat tab (payload.metadata.scheduled_task_id)
    #    - 3 newer sessions in After window (2026-12-05) so max_sessions=2 would starve Before if sliced pre-window!
    db_file = tmp_path / "timing_reg.sqlite3"
    conn = _sql.connect(db_file)
    conn.executescript("""
        CREATE TABLE documents (name TEXT PRIMARY KEY);
        CREATE TABLE document_rows (name TEXT, key TEXT, body BLOB, PRIMARY KEY (name, key));
        CREATE TABLE streams (id INTEGER PRIMARY KEY, name TEXT UNIQUE, generation INTEGER, dictionary BLOB);
        CREATE TABLE stream_events (id INTEGER PRIMARY KEY, name INTEGER, sequence INTEGER, turn_id TEXT, kind TEXT, body BLOB);
        CREATE INDEX stream_kind ON stream_events (name, kind, sequence);
        """)
    conn.execute("INSERT INTO documents(name) VALUES ('tabs.json'), ('workspaces/index.json')")
    # Workspace 'ws-hub' at /work/claude_hub MUST NOT substring-match tab cwd /work/claude_hub_workspace
    ws_hub = {"id": "ws-hub", "name": "claude_hub", "path": str(tmp_path / "claude_hub")}
    (tmp_path / "claude_hub").mkdir()
    (tmp_path / "claude_hub_workspace").mkdir()
    conn.execute(
        "INSERT INTO document_rows VALUES ('workspaces/index.json', '[\"workspaces\",0]', ?)",
        (pack(ws_hub, b""),),
    )

    def _add_tab_stream(
        sid: int,
        tab_id: str,
        cwd: str,
        started_iso: str,
        ended_iso: str,
        meta_dict: dict,
    ) -> None:
        conn.execute(
            "INSERT INTO document_rows VALUES ('tabs.json', ?, ?)",
            (
                f'["tabs","{tab_id}"]',
                pack({"id": tab_id, "name": tab_id, "agent_type": "maso", "cwd": cwd}, b""),
            ),
        )
        conn.execute(
            "INSERT INTO streams VALUES (?, ?, 1, ?)",
            (sid, f"workspaces/default/agent_streams/terminal-tab-{tab_id}.jsonl", b""),
        )
        ev_start = {
            "type": "turn_started",
            "turn_id": f"t-{sid}",
            "tab_id": tab_id,
            "agent_type": "maso",
            "created_at": started_iso,
            "payload": {"metadata": meta_dict},
        }
        ev_end = {
            "type": "turn_completed",
            "turn_id": f"t-{sid}",
            "tab_id": tab_id,
            "agent_type": "maso",
            "created_at": ended_iso,
            "payload": {"status": "completed"},
        }
        conn.execute(
            "INSERT INTO stream_events VALUES (?, ?, 1, ?, 'turn_started', ?)",
            (sid * 10 + 1, sid, f"t-{sid}", pack(ev_start, b"")),
        )
        conn.execute(
            "INSERT INTO stream_events VALUES (?, ?, 2, ?, 'turn_completed', ?)",
            (sid * 10 + 2, sid, f"t-{sid}", pack(ev_end, b"")),
        )

    _add_tab_stream(
        1,
        "tab-before-human",
        str(tmp_path / "claude_hub_workspace"),
        "2026-11-28T04:00:00Z",
        "2026-11-28T04:01:00Z",
        {"origin": "web"},
    )
    _add_tab_stream(
        2,
        "tab-before-sched",
        str(tmp_path / "claude_hub"),
        "2026-11-28T05:00:00Z",
        "2026-11-28T05:01:00Z",
        {"scheduled_task_id": "sched-1"},
    )
    for k in range(3):
        _add_tab_stream(
            10 + k,
            f"tab-after-{k}",
            str(tmp_path / "claude_hub"),
            f"2026-12-05T0{k}:00:00Z",
            f"2026-12-05T0{k}:01:00Z",
            {"origin": "web"},
        )
    conn.commit()
    conn.close()

    # Before window (2026-11-25..2026-12-01) with max_sessions=2 MUST find tab-before-human (1) and exclude scheduled_task!
    ov_b = analyze_timing_overview_sync(
        time_range="all",
        start_date="2026-11-25",
        end_date="2026-12-01",
        max_sessions=2,
        include_automated=False,
        tz="UTC",
        db_path=db_file,
    )
    assert ov_b.sessions_analyzed == 1
    assert ov_b.top_sessions[0].tab_id == "tab-before-human"
    assert ov_b.top_sessions[0].workspace_id is None  # /claude_hub_workspace != /claude_hub

    ins_b = analyze_forensic_insights_sync(
        time_range="all",
        start_date="2026-11-25",
        end_date="2026-12-01",
        max_sessions=2,
        include_automated=False,
        tz="UTC",
        db_path=db_file,
    )
    assert ins_b.sessions_scanned == 1
    assert ins_b.turns_scanned == 1

    # With include_automated=True, scheduled_task turn is also included (2 sessions, 2 turns)
    ins_b_auto = analyze_forensic_insights_sync(
        time_range="all",
        start_date="2026-11-25",
        end_date="2026-12-01",
        max_sessions=5,
        include_automated=True,
        tz="UTC",
        db_path=db_file,
    )
    assert ins_b_auto.sessions_scanned == 2
    assert ins_b_auto.turns_scanned == 2

    # 3. Default min_tasks=6 allows exact two-sided Wilcoxon (2/64 = 0.03125 < 0.05) to reach pareto_win
    six_tasks = [
        PairedTaskTrials(
            task_id=f"g-{i}",
            category="bugfix",
            baseline=[TrialOutcome(passed=True, duration_ms=10000 + i * 300) for _ in range(3)],
            candidate=[TrialOutcome(passed=True, duration_ms=6000 + i * 180) for _ in range(3)],
        )
        for i in range(6)
    ]
    assert evaluate_paired_replay(six_tasks)["verdict"] == "pareto_win"
