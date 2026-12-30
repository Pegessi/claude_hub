"""Comprehensive unit & integration tests for Stream 4A:

- Zero-token pre-probe scheduling (`probe_cmd`, `PROBE_SKIPPED`, `[Probe Triggered]`,
  timeout process-group SIGKILL, secret masking, legacy persistence compatibility).
- `claude-hub schedule watch` and recurring `chat_turn` exit-2 hard gate.
- Top-level `claude-hub wait-for` (`probe_trigger_on="zero"`, `auto_delete_after_trigger`,
  `expires_at` timeout notification & cleanup).
- Tiered `sleep` guards (`shell_signal_guard.py` BASH_ENV wrapper + Claude `PreToolUse` hook).
- CLI 8KB head+tail truncation with 0o600 spill file (`--full` / `--json` bypass),
  fuzzy command suggestions (`difflib`), and `dot journal --tail-entries`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List

import click
import httpx
import pytest
from click.testing import CliRunner
from pytest import MonkeyPatch

from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubClient
from claude_hub.cli.main import cli
from claude_hub.cli.output import bound_text_output
from claude_hub.models import (
    AgentType,
    ScheduledTask,
    ScheduledTaskCreate,
    ScheduledTaskKind,
    ScheduledTaskRunStatus,
    SessionKind,
)
from claude_hub.services.agent_stream.providers import claude_pretool_bash_hook as pretool_hook
from claude_hub.services.agent_stream.providers import shell_signal_guard as guard
from claude_hub.services.ttyd_manager import ttyd_manager
from claude_hub.services.workspace_manager import WorkspaceManager

_wm = import_module("claude_hub.services.workspace_manager")


@pytest.fixture()
def isolated_manager(monkeypatch: MonkeyPatch, tmp_path: Path) -> WorkspaceManager:
    """Create a WorkspaceManager whose schedule persistence lives in tmp_path."""
    root = tmp_path / "workspaces"
    root.mkdir(parents=True, exist_ok=True)
    index_file = root / "index.json"
    sched_file = root / "scheduled_tasks.json"
    monkeypatch.setattr(_wm, "STATE_ROOT", root)
    monkeypatch.setattr(_wm, "INDEX_FILE", index_file)
    monkeypatch.setattr(_wm, "SCHEDULED_TASKS_FILE", sched_file)
    monkeypatch.setattr(_wm._persistence, "INDEX_FILE", index_file)
    monkeypatch.setattr(_wm._state, "INDEX_FILE", index_file)
    monkeypatch.setattr(_wm._scheduling, "SCHEDULED_TASKS_FILE", sched_file)
    return WorkspaceManager()


def _stub_chat_tab(
    monkeypatch: MonkeyPatch,
    tab_id: str = "chat-probe-1",
    *,
    cwd: str | None = None,
    agent_type: AgentType = AgentType.CLAUDE,
) -> SimpleNamespace:
    tab = SimpleNamespace(
        id=tab_id,
        agent_type=agent_type,
        session_kind=SessionKind.CHAT,
        workspace_role=None,
        archived=False,
        cwd=cwd,
    )
    monkeypatch.setattr(ttyd_manager, "get_tab", lambda tid: tab if tid == tab_id else None)
    return tab


def _stub_goal_state(monkeypatch: MonkeyPatch, active_goal: Any = None) -> Dict[str, Any]:
    state: Dict[str, Any] = {"goal": active_goal}
    locks: Dict[str, asyncio.Lock] = {}
    goal_module = import_module("claude_hub.services.goal_run")

    async def refresh_current(_tab_id: str) -> Any:
        return state.get("goal")

    monkeypatch.setattr(
        goal_module,
        "get_goal_manager",
        lambda: SimpleNamespace(
            current=lambda _tab_id: state.get("goal"),
            refresh_current=refresh_current,
            store=SimpleNamespace(review_steer_receipt=lambda *_: None),
            has_goal_history=lambda _tab_id: state.get("goal") is not None,
        ),
    )
    monkeypatch.setattr(
        goal_module,
        "get_goal_admission_lock",
        lambda tab_id: locks.setdefault(tab_id, asyncio.Lock()),
    )
    return state


def _patch_cli_client(
    monkeypatch: MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> List[httpx.Request]:
    captured: List[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return handler(request)

    monkeypatch.setattr(
        cli_main,
        "get_client",
        lambda _ctx: HubClient(
            base_url="http://testserver", transport=httpx.MockTransport(recording)
        ),
    )
    return captured


# ---------------------------------------------------------------------------
# 1. Pre-probe zero-token scheduler engine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_probe_nonzero_skips_with_zero_tokens_and_triggers_with_masked_header(
    isolated_manager: WorkspaceManager, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    _stub_chat_tab(monkeypatch, "chat-p1", cwd=str(tmp_path))
    _stub_goal_state(monkeypatch)

    dispatched_messages: List[str] = []
    readiness_calls = 0

    async def dispatch(run: Any, _task: ScheduledTask) -> None:
        dispatched_messages.append(run.message)

    async def readiness(_tab_id: str) -> bool:
        nonlocal readiness_calls
        readiness_calls += 1
        return True

    isolated_manager.configure_scheduled_chat_dispatch(dispatch)
    isolated_manager.configure_scheduled_chat_readiness(readiness)

    flag_file = tmp_path / "alert.txt"
    probe_cmd = (
        f'if [ -f "{flag_file}" ]; then '
        f'cat "{flag_file}"; echo "err detail" >&2; exit 1; '
        "else exit 0; fi"
    )
    task = isolated_manager.create_scheduled_task(
        ScheduledTaskCreate(
            name="disk-watch",
            kind=ScheduledTaskKind.CHAT_TURN,
            interval_seconds=60,
            tab_id="chat-p1",
            message="Investigate the alert above.",
            probe_cmd=probe_cmd,
            probe_trigger_on="nonzero",
        )
    )

    # Tick 1: rc == 0 -> silent skip, 0 LLM wakeups, 0 runtime cold-start probes.
    t1 = datetime.now() + timedelta(seconds=65)
    skip_run = await isolated_manager._fire_scheduled_task(task, t1)
    assert skip_run is not None
    assert skip_run.status == ScheduledTaskRunStatus.PROBE_SKIPPED
    assert dispatched_messages == []
    assert readiness_calls == 0
    assert task.probe_skip_count == 1
    assert task.run_count == 0
    assert task.last_status == "probe_skipped"
    assert task.last_probe_exit_code == 0
    assert task.next_run_at is not None and task.next_run_at > t1
    # Never admitted into ChatMessageInbox.
    assert skip_run.id not in isolated_manager._delivery_inbox().messages

    # Tick 2: rc == 1 with secret token and >4KB output -> wakes LLM with [Probe Triggered] header.
    big_payload = "ALERT_HEAD " + ("X" * 5000) + " token=sk-secret1234567890abcd ALERT_TAIL"
    flag_file.write_text(big_payload, encoding="utf-8")
    t2 = t1 + timedelta(seconds=65)
    wake_run = await isolated_manager._fire_scheduled_task(task, t2)
    assert wake_run is not None
    assert len(dispatched_messages) == 1
    assert readiness_calls == 1
    assert task.run_count == 1
    assert task.probe_skip_count == 1
    delivered = dispatched_messages[0]
    assert delivered.startswith("[Probe Triggered]\n")
    assert "exit_code: 1" in delivered
    assert "[REDACTED]" in delivered
    assert "sk-secret1234567890abcd" not in delivered
    assert "ALERT_HEAD" in delivered
    assert "ALERT_TAIL" in delivered
    assert "Investigate the alert above." in delivered
    # Prefix output body is bounded (header + <=4096 body + prompt).
    probe_section = delivered.split("---\n", 1)[0]
    assert len(probe_section) <= 4600
    # Original schedule prompt is never mutated.
    assert task.message == "Investigate the alert above."


@pytest.mark.asyncio
async def test_probe_stdout_nonempty_and_stdout_changed_modes(
    isolated_manager: WorkspaceManager, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    _stub_chat_tab(monkeypatch, "chat-p2", cwd=str(tmp_path))
    _stub_goal_state(monkeypatch)
    dispatched: List[str] = []

    async def dispatch(run: Any, _task: ScheduledTask) -> None:
        dispatched.append(run.message)

    isolated_manager.configure_scheduled_chat_dispatch(dispatch)

    # 1) stdout_nonempty: grep returning rc=1 with empty stdout must skip, not trigger.
    status_file = tmp_path / "status.log"
    status_file.write_text("pending\n", encoding="utf-8")
    t_nonempty = isolated_manager.create_scheduled_task(
        ScheduledTaskCreate(
            name="grep-watch",
            kind=ScheduledTaskKind.CHAT_TURN,
            interval_seconds=30,
            tab_id="chat-p2",
            message="Handle READY",
            probe_cmd=f'grep READY "{status_file}"',
            probe_trigger_on="stdout_nonempty",
        )
    )
    t0 = datetime.now() + timedelta(seconds=35)
    await isolated_manager._fire_scheduled_task(t_nonempty, t0)
    assert dispatched == []
    assert t_nonempty.probe_skip_count == 1

    status_file.write_text("READY job=42\n", encoding="utf-8")
    wake_nonempty = await isolated_manager._fire_scheduled_task(
        t_nonempty, t0 + timedelta(seconds=35)
    )
    assert wake_nonempty is not None
    assert len(dispatched) == 1
    assert "READY job=42" in dispatched[0]
    await isolated_manager.on_scheduled_chat_turn_completed(
        "chat-p2", wake_nonempty.client_turn_id, "completed"
    )

    # 2) stdout_changed: tick 1 records baseline, tick 2 unchanged skips, tick 3 changed triggers.
    dispatched.clear()
    ver_file = tmp_path / "version.txt"
    ver_file.write_text("v1\n", encoding="utf-8")
    t_changed = isolated_manager.create_scheduled_task(
        ScheduledTaskCreate(
            name="ver-watch",
            kind=ScheduledTaskKind.CHAT_TURN,
            interval_seconds=30,
            tab_id="chat-p2",
            message="Version changed",
            probe_cmd=f'cat "{ver_file}"',
            probe_trigger_on="stdout_changed",
        )
    )
    t1 = t0 + timedelta(seconds=100)
    await isolated_manager._fire_scheduled_task(t_changed, t1)
    assert dispatched == [] and t_changed.probe_skip_count == 1
    await isolated_manager._fire_scheduled_task(t_changed, t1 + timedelta(seconds=35))
    assert dispatched == [] and t_changed.probe_skip_count == 2
    ver_file.write_text("v2\n", encoding="utf-8")
    await isolated_manager._fire_scheduled_task(t_changed, t1 + timedelta(seconds=70))
    assert len(dispatched) == 1 and "v2" in dispatched[0]


@pytest.mark.asyncio
async def test_probe_timeout_kills_entire_process_group_with_sigkill(
    isolated_manager: WorkspaceManager, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    _stub_chat_tab(monkeypatch, "chat-p3", cwd=str(tmp_path))
    _stub_goal_state(monkeypatch)
    dispatched: List[str] = []

    async def dispatch(run: Any, _task: ScheduledTask) -> None:
        dispatched.append(run.message)

    isolated_manager.configure_scheduled_chat_dispatch(dispatch)
    pid_file = tmp_path / "child.pid"
    task = isolated_manager.create_scheduled_task(
        ScheduledTaskCreate(
            name="timeout-watch",
            kind=ScheduledTaskKind.CHAT_TURN,
            interval_seconds=30,
            tab_id="chat-p3",
            message="Probe failed",
            probe_cmd=f'(sleep 30) & echo $! > "{pid_file}"; wait',
            probe_timeout_seconds=1,
            probe_trigger_on="nonzero",
        )
    )
    started = time.monotonic()
    await isolated_manager._fire_scheduled_task(task, datetime.now() + timedelta(seconds=35))
    elapsed = time.monotonic() - started
    assert elapsed < 5.0
    assert len(dispatched) == 1
    assert "exit_code: timeout" in dispatched[0]
    # Verify grandchild process in the probe's process group was reaped (no zombie/orphan).
    if pid_file.exists():
        child_pid = int(pid_file.read_text().strip())
        await asyncio.sleep(0.1)
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)


@pytest.mark.asyncio
async def test_wait_for_zero_trigger_auto_deletes_even_when_chat_initially_busy(
    isolated_manager: WorkspaceManager, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    _stub_chat_tab(monkeypatch, "chat-wf1", cwd=str(tmp_path))
    goal_state = _stub_goal_state(monkeypatch)
    dispatched: List[str] = []

    async def dispatch(run: Any, _task: ScheduledTask) -> None:
        dispatched.append(run.message)

    isolated_manager.configure_scheduled_chat_dispatch(dispatch)
    ready_file = tmp_path / "ready.flag"

    # Case A: idle Chat -> skips while false, triggers on rc==0 and auto-deletes immediately.
    task = isolated_manager.create_scheduled_task(
        ScheduledTaskCreate(
            name="wait-for-ready",
            kind=ScheduledTaskKind.CHAT_TURN,
            interval_seconds=10,
            tab_id="chat-wf1",
            message="Proceed with evaluation",
            probe_cmd=f'test -f "{ready_file}" && echo READY_OK',
            probe_trigger_on="zero",
            auto_delete_after_trigger=True,
            expires_at=datetime.now() + timedelta(hours=1),
        )
    )
    t1 = datetime.now() + timedelta(seconds=15)
    await isolated_manager._fire_scheduled_task(task, t1)
    assert dispatched == []
    assert task.probe_skip_count == 1
    assert task.id in isolated_manager.scheduled_tasks

    ready_file.write_text("ok", encoding="utf-8")
    t2 = t1 + timedelta(seconds=15)
    wake_ready = await isolated_manager._fire_scheduled_task(task, t2)
    assert wake_ready is not None
    assert len(dispatched) == 1
    assert "READY_OK" in dispatched[0]
    assert "Proceed with evaluation" in dispatched[0]
    assert task.id not in isolated_manager.scheduled_tasks
    await isolated_manager.on_scheduled_chat_turn_completed(
        "chat-wf1", wake_ready.client_turn_id, "completed"
    )

    # Case B: Chat busy with active Goal when probe triggers -> waits safely, then auto-deletes on delivery.
    dispatched.clear()
    goal_state["goal"] = SimpleNamespace(
        status=SimpleNamespace(value="active"), dispatch_state=SimpleNamespace(value="idle")
    )
    task_busy = isolated_manager.create_scheduled_task(
        ScheduledTaskCreate(
            name="wait-for-busy",
            kind=ScheduledTaskKind.CHAT_TURN,
            interval_seconds=10,
            tab_id="chat-wf1",
            message="Continue after goal",
            probe_cmd="true",
            probe_trigger_on="zero",
            auto_delete_after_trigger=True,
            expires_at=datetime.now() + timedelta(hours=1),
        )
    )
    t3 = t2 + timedelta(seconds=20)
    run_busy = await isolated_manager._fire_scheduled_task(task_busy, t3)
    assert run_busy is not None
    assert run_busy.status == ScheduledTaskRunStatus.WAITING
    assert dispatched == []
    # Future probes are stopped immediately while waiting to deliver.
    assert task_busy.enabled is False and task_busy.next_run_at is None
    assert task_busy.id in isolated_manager.scheduled_tasks

    # Goal finishes -> drain delivers the waiting turn and auto-deletes the schedule.
    goal_state["goal"] = None
    await isolated_manager._drain_scheduled_chat_runs("chat-wf1")
    assert len(dispatched) == 1
    assert "Continue after goal" in dispatched[0]
    assert task_busy.id not in isolated_manager.scheduled_tasks


@pytest.mark.asyncio
async def test_wait_for_expires_at_sends_timeout_notice_and_cleans_up(
    isolated_manager: WorkspaceManager, monkeypatch: MonkeyPatch
) -> None:
    _stub_chat_tab(monkeypatch, "chat-exp1")
    _stub_goal_state(monkeypatch)
    dispatched: List[str] = []

    async def dispatch(run: Any, _task: ScheduledTask) -> None:
        dispatched.append(run.message)

    isolated_manager.configure_scheduled_chat_dispatch(dispatch)
    now = datetime.now()
    task = isolated_manager.create_scheduled_task(
        ScheduledTaskCreate(
            name="wait-for-expiring",
            kind=ScheduledTaskKind.CHAT_TURN,
            interval_seconds=300,
            tab_id="chat-exp1",
            message="Check why build stalled",
            probe_cmd="false",
            probe_trigger_on="zero",
            auto_delete_after_trigger=True,
            expires_at=now + timedelta(seconds=60),
        )
    )
    # Even though next_run_at is +300s, _tick_scheduled_tasks fires expiration at +70s.
    monkeypatch.setattr(isolated_manager, "_runtime_now", lambda: now + timedelta(seconds=70))
    await isolated_manager._tick_scheduled_tasks()
    assert len(dispatched) == 1
    assert "[Wait-For Timeout]" in dispatched[0]
    assert "Check why build stalled" in dispatched[0]
    assert task.id not in isolated_manager.scheduled_tasks


@pytest.mark.asyncio
async def test_legacy_persisted_scheduled_tasks_remain_compatible(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Old scheduled_tasks.json records without probe fields load and fire unchanged."""
    root = tmp_path / "legacy_ws"
    root.mkdir(parents=True, exist_ok=True)
    index_file = root / "index.json"
    sched_file = root / "scheduled_tasks.json"
    monkeypatch.setattr(_wm, "STATE_ROOT", root)
    monkeypatch.setattr(_wm, "INDEX_FILE", index_file)
    monkeypatch.setattr(_wm, "SCHEDULED_TASKS_FILE", sched_file)
    monkeypatch.setattr(_wm._persistence, "INDEX_FILE", index_file)
    monkeypatch.setattr(_wm._state, "INDEX_FILE", index_file)
    monkeypatch.setattr(_wm._scheduling, "SCHEDULED_TASKS_FILE", sched_file)

    now = datetime.now()
    legacy_payload = {
        "scheduled_tasks": [
            {
                "id": "legacy-1",
                "name": "Old recurring chat",
                "kind": "chat_turn",
                "enabled": True,
                "interval_seconds": 300,
                "tab_id": "chat-legacy",
                "agent_type": "claude",
                "message": "Legacy check",
                "next_run_at": (now - timedelta(seconds=5)).isoformat(),
                "run_count": 3,
                "created_at": (now - timedelta(days=2)).isoformat(),
                "updated_at": (now - timedelta(hours=1)).isoformat(),
            }
        ],
        "scheduled_task_runs": [],
    }
    sched_file.write_text(json.dumps(legacy_payload), encoding="utf-8")
    _stub_chat_tab(monkeypatch, "chat-legacy")
    _stub_goal_state(monkeypatch)
    mgr = WorkspaceManager()
    assert "legacy-1" in mgr.scheduled_tasks
    task = mgr.scheduled_tasks["legacy-1"]
    assert task.probe_cmd is None
    assert task.probe_skip_count == 0
    assert task.auto_delete_after_trigger is False

    dispatched: List[str] = []

    async def dispatch(run: Any, _task: ScheduledTask) -> None:
        dispatched.append(run.message)

    mgr.configure_scheduled_chat_dispatch(dispatch)
    await mgr._fire_scheduled_task(task, now)
    assert dispatched == ["Legacy check"]


# ---------------------------------------------------------------------------
# 2. CLI `schedule watch`, `schedule create`/`update` hard gate, `wait-for`
# ---------------------------------------------------------------------------


def test_cli_schedule_create_hard_gate_and_watch_shortcut(monkeypatch: MonkeyPatch) -> None:
    captured = _patch_cli_client(
        monkeypatch,
        lambda req: httpx.Response(
            201,
            json={"id": "st-watch-1", **json.loads(req.content)},
        ),
    )
    runner = CliRunner()

    # Recurring chat_turn without --probe-cmd and without --no-probe-reason -> exit 2 teaching!
    res_blocked = runner.invoke(
        cli,
        [
            "schedule",
            "create",
            "--name",
            "poll-eval",
            "--kind",
            "chat_turn",
            "--interval",
            "300",
            "--tab-id",
            "tab-1",
            "--message",
            "Check eval status",
        ],
    )
    assert res_blocked.exit_code == 2
    assert "claude-hub schedule watch" in res_blocked.output
    assert "--no-probe-reason" in res_blocked.output
    assert captured == []

    # Same for --cron without probe/reason -> exit 2!
    res_cron_blocked = runner.invoke(
        cli,
        [
            "schedule",
            "create",
            "--name",
            "hourly-check",
            "--kind",
            "chat_turn",
            "--cron",
            "0 * * * *",
            "--tab-id",
            "tab-1",
            "--message",
            "Hourly check",
        ],
    )
    assert res_cron_blocked.exit_code == 2
    assert "claude-hub schedule watch" in res_cron_blocked.output
    assert captured == []

    # Explicit --no-probe-reason passes gate.
    res_reason = runner.invoke(
        cli,
        [
            "schedule",
            "create",
            "--name",
            "daily-digest",
            "--kind",
            "chat_turn",
            "--cron",
            "0 9 * * *",
            "--tab-id",
            "tab-1",
            "--message",
            "Write daily summary",
            "--no-probe-reason",
            "Requires natural language digest every morning",
        ],
    )
    assert res_reason.exit_code == 0, res_reason.output
    assert len(captured) == 1
    assert json.loads(captured[0].content)["no_probe_reason"] == (
        "Requires natural language digest every morning"
    )

    # First-class `schedule watch` creates recurring chat_turn with --probe-cmd seamlessly.
    res_watch = runner.invoke(
        cli,
        [
            "--json",
            "schedule",
            "watch",
            "--probe-cmd",
            "test $(df -P / | awk 'NR==2{print int($5)}') -lt 90",
            "--interval",
            "5m",
            "--tab-id",
            "tab-1",
            "--message",
            "Clean disk space",
        ],
    )
    assert res_watch.exit_code == 0, res_watch.output
    watch_body = json.loads(captured[-1].content)
    assert watch_body["kind"] == "chat_turn"
    assert watch_body["interval_seconds"] == 300
    assert watch_body["probe_trigger_on"] == "nonzero"
    assert "df -P /" in watch_body["probe_cmd"]


def test_cli_schedule_update_hard_gate_blocks_converting_chat_turn_without_probe(
    monkeypatch: MonkeyPatch,
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/api/scheduled-tasks/st-1":
            return httpx.Response(
                200,
                json={
                    "id": "st-1",
                    "name": "one-shot-chat",
                    "kind": "chat_turn",
                    "run_at": "2026-12-22T00:00:00",
                    "tab_id": "tab-1",
                    "message": "Ping",
                },
            )
        return httpx.Response(200, json={"id": "st-1", **json.loads(req.content)})

    captured = _patch_cli_client(monkeypatch, handler)
    runner = CliRunner()

    # Converting a one-shot chat_turn to recurring without probe/reason exits 2.
    res = runner.invoke(cli, ["schedule", "update", "st-1", "--interval", "600"])
    assert res.exit_code == 2
    assert "claude-hub schedule watch" in res.output
    assert all(r.method == "GET" for r in captured)

    # Providing --probe-cmd succeeds without even needing GET.
    captured.clear()
    res_ok = runner.invoke(
        cli,
        ["schedule", "update", "st-1", "--interval", "600", "--probe-cmd", "test -f /tmp/ok"],
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert [r.method for r in captured] == ["PATCH"]


def test_cli_wait_for_registers_zero_trigger_auto_delete_schedule_fast(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    captured = _patch_cli_client(
        monkeypatch,
        lambda req: httpx.Response(201, json={"id": "wf-123", **json.loads(req.content)}),
    )
    monkeypatch.setenv("CLAUDE_HUB_TAB_ID", "tab-env-9")
    monkeypatch.chdir(tmp_path)

    started = time.monotonic()
    res = CliRunner().invoke(
        cli,
        [
            "wait-for",
            "--cmd",
            "grep -q COMPLETED status.txt",
            "--every",
            "30s",
            "--timeout",
            "2h",
            "--message",
            "Summarize evaluation results",
        ],
    )
    elapsed = time.monotonic() - started
    assert res.exit_code == 0, res.output
    assert elapsed < 2.0
    assert "后台零 Token 探针已接管监控" in res.output
    assert len(captured) == 1
    assert captured[0].method == "POST" and captured[0].url.path == "/api/scheduled-tasks"
    body = json.loads(captured[0].content)
    assert body["kind"] == "chat_turn"
    assert body["tab_id"] == "tab-env-9"
    assert body["interval_seconds"] == 30
    assert body["probe_cmd"] == "grep -q COMPLETED status.txt"
    assert body["probe_trigger_on"] == "zero"
    assert body["auto_delete_after_trigger"] is True
    assert body["probe_cwd"] == str(tmp_path)
    expires = datetime.fromisoformat(body["expires_at"])
    assert (
        timedelta(hours=1, minutes=55)
        <= (expires - datetime.now())
        <= timedelta(hours=2, minutes=5)
    )

    # Invalid timeout < every returns exit 2.
    bad = CliRunner().invoke(
        cli,
        [
            "wait-for",
            "--cmd",
            "true",
            "--every",
            "60s",
            "--timeout",
            "30s",
            "--message",
            "nope",
        ],
    )
    assert bad.exit_code == 2


# ---------------------------------------------------------------------------
# 3. Tiered sleep guards (Claude PreToolUse hook + shell_signal_guard BASH_ENV)
# ---------------------------------------------------------------------------


def test_claude_pretool_bash_hook_tiered_sleep_behavior() -> None:
    hook_path = Path(pretool_hook.__file__).resolve()

    def run_hook(
        payload: Dict[str, Any], *, env_extra: Dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k != guard.DISABLE_SLEEP_GUARD_ENV}
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(hook_path)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )

    # <= 15s and < 60s pass with zero noise.
    for cmd in (
        "sleep 5 && curl -sf http://localhost:8000/health",
        "sleep 15",
        "sleep 30",
        "nohup sleep 600 >/dev/null 2>&1 & echo $!",
        "sleep 600 &",
        "(sleep 120 && echo done) &",
        'echo "sleep 120"',
        "# sleep 120\necho ok",
        "cat <<'EOF'\nsleep 120\nEOF",
    ):
        res = run_hook({"tool_name": "Bash", "tool_input": {"command": cmd}})
        assert res.returncode == 0, f"Unexpectedly blocked {cmd!r}: {res.stderr}"
        assert res.stderr == ""

    # Non-Bash tools pass silently.
    res_read = run_hook({"tool_name": "Read", "tool_input": {"file_path": "/tmp/x"}})
    assert res_read.returncode == 0 and res_read.stderr == ""

    # Standalone synchronous sleep >= 60s -> exit 2 with wait-for suggestion on stderr.
    res_block = run_hook(
        {
            "tool_name": "Bash",
            "tool_input": {"command": "sleep 60 && curl -sf http://localhost:8000/health"},
        }
    )
    assert res_block.returncode == 2
    assert "claude-hub wait-for --cmd" in res_block.stderr
    assert "curl -sf http://localhost:8000/health" in res_block.stderr

    # Loop with sleep >= 60s -> exit 2 suggesting the loop condition.
    res_loop = run_hook(
        {
            "tool_name": "Bash",
            "tool_input": {"command": "while ! grep -q DONE status.txt; do sleep 90; done"},
        }
    )
    assert res_loop.returncode == 2
    assert "grep -q DONE status.txt" in res_loop.stderr

    # Duration suffix (2m = 120s) -> exit 2.
    res_min = run_hook({"tool_name": "Bash", "tool_input": {"command": "sleep 2m"}})
    assert res_min.returncode == 2

    # Escape hatch disables hook cleanly.
    res_disabled = run_hook(
        {"tool_name": "Bash", "tool_input": {"command": "sleep 120"}},
        env_extra={guard.DISABLE_SLEEP_GUARD_ENV: "1"},
    )
    assert res_disabled.returncode == 0

    # Settings fragment helper returns standard Claude Code PreToolUse schema.
    cfg = pretool_hook.build_pretool_bash_hook_settings("/usr/bin/python3")
    pre = cfg["hooks"]["PreToolUse"][0]
    assert pre["matcher"] == "Bash"
    assert "claude_pretool_bash_hook.py" in pre["hooks"][0]["command"]


@pytest.mark.skipif(not guard.available(), reason="requires POSIX shell_signal_guard")
def test_shell_signal_guard_sleep_wrapper_tiers(tmp_path: Path) -> None:
    env = {
        k: v for k, v in os.environ.items() if k not in ("BASH_ENV", guard.DISABLE_SLEEP_GUARD_ENV)
    }
    home = tmp_path / "home"
    home.mkdir()
    env["HOME"] = str(home)
    assert guard.apply(env, "antigravity", {"CLAUDE_HUB_HOME": str(tmp_path)}) is True

    # 1) Short sleep (<= 15s) passes silently with exit 0.
    short = subprocess.run(
        ["/bin/bash", "-c", "sleep 0.05 && echo SHORT_OK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert short.returncode == 0
    assert short.stdout.strip() == "SHORT_OK"
    assert short.stderr == ""

    # 2) Ultra-long sync sleep (> 300s, including suffix & dynamic variable) rejected immediately with exit 2.
    for cmd in ("sleep 600", "sleep 10m", 'N=400; sleep "$N"'):
        started = time.monotonic()
        res = subprocess.run(
            ["/bin/bash", "-c", cmd],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert time.monotonic() - started < 5.0
        assert res.returncode == 2, f"{cmd!r} -> rc={res.returncode}"
        assert "[Efficiency Hint]" in res.stderr
        assert "claude-hub wait-for" in res.stderr

    # 3) Medium-long sync sleep (60..300s) emits [Efficiency Hint] on stderr before sleeping.
    proc = subprocess.Popen(
        ["/bin/bash", "-c", "sleep 65"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stderr is not None
        hint_line = proc.stderr.readline()
        assert "[Efficiency Hint]" in hint_line
        assert "claude-hub wait-for" in hint_line
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    # 4) Background subshell `sleep 600 &` does not trigger the foreground guard.
    bg = subprocess.run(
        [
            "/bin/bash",
            "-c",
            "set -m; sleep 600 & pid=$!; sleep 0.05; "
            "kill -0 $pid && echo BG_OK; "
            "kill -TERM -- -$pid 2>/dev/null || true; "
            "wait $pid 2>/dev/null || true; "
            "kill -KILL -- -$pid 2>/dev/null || true",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert bg.returncode == 0
    assert "BG_OK" in bg.stdout
    assert "[Efficiency Hint]" not in bg.stderr


# ---------------------------------------------------------------------------
# 4. CLI 8KB truncation + spill file, fuzzy command match, dot journal tail
# ---------------------------------------------------------------------------


def test_cli_output_8kb_truncation_spill_file_and_full_json_bypass(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    payload_text = (
        "HEAD_MARK_" + ("A" * 5000) + "_MIDDLE_SECRET_LINE_" + ("B" * 5000) + "_TAIL_MARK"
    )
    assert len(payload_text) > 8192

    # Direct bound_text_output unit check (head 4096 + tail 4096 + 0o600 spill file).
    bounded = bound_text_output(payload_text, output_dir=tmp_path)
    assert bounded.startswith(payload_text[:4096])
    assert bounded.endswith(payload_text[-4096:])
    assert "_MIDDLE_SECRET_LINE_" not in bounded
    match = re.search(r"(/[^\s]+claude_hub_cli_out_[^\s]+\.txt)", bounded)
    assert match is not None, bounded
    spill_path = Path(match.group(1))
    assert spill_path.is_file()
    assert stat.S_IMODE(spill_path.stat().st_mode) == 0o600
    assert spill_path.read_text(encoding="utf-8") == payload_text
    assert "rg -n" in bounded

    # CLI end-to-end: default text mode truncates, --full disables truncation, --json emits full JSON.
    _patch_cli_client(
        monkeypatch,
        lambda _req: httpx.Response(200, json={"id": "st-big", "body": payload_text}),
    )
    runner = CliRunner()

    res_trunc = runner.invoke(cli, ["schedule", "get", "st-big"])
    assert res_trunc.exit_code == 0, res_trunc.output
    assert "Truncated" in res_trunc.output
    assert "rg -n" in res_trunc.output
    spill_match = re.search(r"(/tmp/claude_hub_cli_out_[^\s]+\.txt)", res_trunc.output)
    assert spill_match is not None
    created_spill = Path(spill_match.group(1))
    try:
        assert created_spill.is_file()
        assert stat.S_IMODE(created_spill.stat().st_mode) == 0o600
        assert "_MIDDLE_SECRET_LINE_" in created_spill.read_text(encoding="utf-8")
    finally:
        created_spill.unlink(missing_ok=True)

    res_full = runner.invoke(cli, ["--full", "schedule", "get", "st-big"])
    assert res_full.exit_code == 0, res_full.output
    assert "_MIDDLE_SECRET_LINE_" in res_full.output
    assert "Truncated" not in res_full.output

    res_json = runner.invoke(cli, ["--json", "schedule", "get", "st-big"])
    assert res_json.exit_code == 0, res_json.output
    parsed = json.loads(res_json.output)
    assert parsed["body"] == payload_text


def test_cli_fuzzy_command_suggestions() -> None:
    runner = CliRunner()

    res_sched = runner.invoke(cli, ["scheudle"])
    assert res_sched.exit_code == 2
    assert "Did you mean" in res_sched.output
    assert "schedule" in res_sched.output

    res_wf = runner.invoke(cli, ["waitfor"])
    assert res_wf.exit_code == 2
    assert "wait-for" in res_wf.output

    res_watch = runner.invoke(cli, ["schedule", "watc"])
    assert res_watch.exit_code == 2
    assert "watch" in res_watch.output


def test_cli_dot_journal_tail_entries(monkeypatch: MonkeyPatch) -> None:
    journal_text = "\n\n".join(
        [
            "## 09:00 · user\n\nEntry one",
            "## 09:05 · dot\n\nEntry two",
            "## 10:00 · user\n\nEntry three",
            "## 10:05 · dot\n\nEntry four",
            "## 11:00 · user\n\nEntry five",
        ]
    )
    _patch_cli_client(
        monkeypatch,
        lambda _req: httpx.Response(
            200, json={"days": ["2026-12-21"], "day": "2026-12-21", "text": journal_text}
        ),
    )
    runner = CliRunner()

    res_tail = runner.invoke(cli, ["dot", "journal", "--tail-entries", "2"])
    assert res_tail.exit_code == 0, res_tail.output
    assert "showing last 2 of 5 entries" in res_tail.output
    assert "Entry four" in res_tail.output
    assert "Entry five" in res_tail.output
    assert "Entry one" not in res_tail.output
    assert "Entry three" not in res_tail.output

    res_json = runner.invoke(cli, ["--json", "dot", "journal", "--tail-entries", "2"])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["returned_entries"] == 2
    assert data["total_entries"] == 5
    assert "Entry four" in data["text"] and "Entry one" not in data["text"]


# ---------------------------------------------------------------------------
# 5. Regression tests for independent review findings (P1 & P2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_review_regressions_expires_clamp_final_probe_null_patch_and_secret_cmd(
    isolated_manager: WorkspaceManager, monkeypatch: MonkeyPatch
) -> None:
    from claude_hub.models import ScheduledTaskUpdate

    _stub_chat_tab(monkeypatch, "chat-rev-1")
    _stub_goal_state(monkeypatch)
    dispatched: List[str] = []

    async def dispatch(run: Any, _task: ScheduledTask) -> None:
        dispatched.append(run.message)

    isolated_manager.configure_scheduled_chat_dispatch(dispatch)
    now = datetime.now()

    # 1) next_run_at clamps to expires_at so the production monitor loop wakes at expiration.
    task = isolated_manager.create_scheduled_task(
        ScheduledTaskCreate(
            name="clamped-wait",
            kind=ScheduledTaskKind.CHAT_TURN,
            interval_seconds=300,
            tab_id="chat-rev-1",
            message="Handle timeout or match",
            probe_cmd="echo 'Authorization: Bearer secret_token_1234567890' >/dev/null; false",
            probe_trigger_on="zero",
            auto_delete_after_trigger=True,
            expires_at=now + timedelta(seconds=60),
        )
    )
    assert task.next_run_at is not None
    assert task.expires_at is not None
    assert task.next_run_at <= task.expires_at

    # 2) Explicit null PATCH for non-nullable probe fields raises ValueError (no state corruption).
    for bad_patch in (
        {"probe_timeout_seconds": None},
        {"probe_trigger_on": None},
        {"auto_delete_after_trigger": None},
    ):
        with pytest.raises(ValueError):
            isolated_manager.update_scheduled_task(
                task.id, ScheduledTaskUpdate.model_validate(bad_patch)
            )
    assert isolated_manager.scheduled_tasks[task.id].probe_timeout_seconds == 30

    # 3) At expiration, one final probe runs; if still unmatched, [Wait-For Timeout] masks secrets in probe_cmd.
    monkeypatch.setattr(isolated_manager, "_runtime_now", lambda: now + timedelta(seconds=70))
    await isolated_manager._tick_scheduled_tasks()
    assert len(dispatched) == 1
    assert "[Wait-For Timeout]" in dispatched[0]
    assert "checked 1 time(s)" in dispatched[0]
    assert "secret_token_1234567890" not in dispatched[0]
    assert "[REDACTED]" in dispatched[0]
    assert task.id not in isolated_manager.scheduled_tasks

    # 4) If condition matches on the final expiration probe, wakes with [Probe Triggered] (not Timeout).
    dispatched.clear()
    await isolated_manager.on_scheduled_chat_turn_completed(
        "chat-rev-1",
        next(iter(isolated_manager.scheduled_task_runs.values())).client_turn_id,
        "completed",
    )
    task_match = isolated_manager.create_scheduled_task(
        ScheduledTaskCreate(
            name="final-probe-match",
            kind=ScheduledTaskKind.CHAT_TURN,
            interval_seconds=300,
            tab_id="chat-rev-1",
            message="Condition matched just in time",
            probe_cmd="echo MATCH_AT_DEADLINE",
            probe_trigger_on="zero",
            auto_delete_after_trigger=True,
            expires_at=now + timedelta(seconds=80),
        )
    )
    monkeypatch.setattr(isolated_manager, "_runtime_now", lambda: now + timedelta(seconds=90))
    await isolated_manager._tick_scheduled_tasks()
    assert len(dispatched) == 1
    assert "[Probe Triggered]" in dispatched[0]
    assert "MATCH_AT_DEADLINE" in dispatched[0]
    assert "[Wait-For Timeout]" not in dispatched[0]
    assert task_match.id not in isolated_manager.scheduled_tasks


@pytest.mark.skipif(not guard.available(), reason="requires POSIX shell_signal_guard")
def test_review_regressions_sleep_wrapper_child_daemon_xtrace_allexport_and_parser(
    tmp_path: Path,
) -> None:
    env = {
        k: v for k, v in os.environ.items() if k not in ("BASH_ENV", guard.DISABLE_SLEEP_GUARD_ENV)
    }
    home = tmp_path / "home"
    home.mkdir()
    env["HOME"] = str(home)
    assert guard.apply(env, "antigravity", {"CLAUDE_HUB_HOME": str(tmp_path)}) is True

    # 1) Background child bash daemon is NOT killed or polluted by BASH_FUNC_sleep%%.
    daemon = subprocess.run(
        [
            "/bin/bash",
            "-c",
            "set -m; nohup /bin/bash -c 'sleep 600' >/dev/null 2>&1 & p=$!; "
            "sleep 0.1; kill -0 $p && echo ALIVE; "
            "kill -TERM -- -$p 2>/dev/null || true; "
            "wait $p 2>/dev/null || true; "
            "kill -KILL -- -$p 2>/dev/null || true",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert daemon.returncode == 0
    assert "ALIVE" in daemon.stdout
    assert "[Efficiency Hint]" not in daemon.stderr

    # 2) bash -x -c "sleep 0.01" does not trace internal _s_* variables.
    xtrace = subprocess.run(
        ["/bin/bash", "-x", "-c", "sleep 0.01"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert xtrace.returncode == 0
    assert "_s_" not in xtrace.stderr

    # 3) bash -a does not export internal _s_* variables into child processes.
    allexport = subprocess.run(
        ["/bin/bash", "-a", "-c", 'sleep 0.01; env | grep "^_s_" || echo CLEAN_A'],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert allexport.returncode == 0
    assert "CLEAN_A" in allexport.stdout

    # 4) Fractional > 300s (sleep 300.5) and `sleep inf` are rejected immediately with exit 2.
    for cmd in ("sleep 300.5", "sleep inf"):
        res = subprocess.run(
            ["/bin/bash", "-c", cmd],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res.returncode == 2, f"{cmd!r} -> {res.returncode}"
        assert "[Efficiency Hint]" in res.stderr

    # 5) detect_sync_long_sleep handles redirected subshells, brace groups, quoted <<EOF, and while true.
    assert guard.detect_sync_long_sleep("(sleep 120 && echo done) >/dev/null 2>&1 &") is None
    assert guard.detect_sync_long_sleep("{ sleep 120; echo done; } &") is None
    assert guard.detect_sync_long_sleep("{ sleep 120; echo done; } >/dev/null 2>&1 &") is None
    assert guard.detect_sync_long_sleep('echo "see <<EOF"\nsleep 120') is not None
    loop_match = guard.detect_sync_long_sleep(
        "while true; do grep -q DONE out.log; sleep 120; done"
    )
    assert loop_match is not None
    assert loop_match.suggested_check_cmd == "grep -q DONE out.log"

    # 6) Case-insensitive fuzzy suggestion on CLI.
    res_upper = CliRunner().invoke(cli, ["SCHEDULE"])
    assert res_upper.exit_code == 2
    assert "schedule" in res_upper.output
