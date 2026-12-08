"""Tests for Step 2 deterministic Harness fixes:
1. runtime/input.py preserves submit_exception class/detail (redacted) & non-frozen timestamp.
2. api/routes/agent_stream/messages.py blocks dispatch to quarantined/failed-stream transports.
3. providers/guidance.py & session.py inject bounded <=1KB, zero-secret, one-shot Turn-1 env snapshot.
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from claude_hub.api import agent_stream
from claude_hub.api.routes.agent_stream import messages
from claude_hub.models import (
    AgentStreamEventType,
    AgentType,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    StreamCapabilities,
    WorkspaceSessionRole,
)
from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter
from claude_hub.services.agent_stream.native import ClaudeNativeSession
from claude_hub.services.agent_stream.providers.guidance import (
    build_startup_env_snapshot,
    strip_guidance_block,
)
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.agent_stream.tailer import SessionTailer


def _make_session(
    workspace_path: str, target: ExecutionTarget = ExecutionTarget.LOCAL
) -> ManagedSession:
    return ManagedSession(
        id="sess-step2",
        workspace_id="ws-1",
        tab_id="tab-step2",
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.CLAUDE,
        status=ManagedSessionStatus.SPAWNING,
        title="Step 2 Test",
        workspace_path=workspace_path,
        tmux_session="tmux-step2",
        target=target,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


def test_build_startup_env_snapshot_bounded_zero_secret(tmp_path: Path) -> None:
    """Startup snapshot reports git/venv/anchors cleanly, caps <=1024B, skips empty dirs."""
    empty = tmp_path / "empty"
    empty.mkdir()
    assert build_startup_env_snapshot(str(empty)) == ""
    assert build_startup_env_snapshot(str(tmp_path / "missing")) == ""

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "feat/demo"], check=True)
    (repo / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
    (repo / ".rgignore").write_text("outputs/\n", encoding="utf-8")
    venv_py = repo / "backend" / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

    snap = build_startup_env_snapshot(str(repo))
    assert "Startup environment snapshot" in snap
    assert f"cwd: {repo}" in snap
    assert "branch=feat/demo" in snap
    assert str(venv_py) in snap
    assert "AGENTS.md" in snap and ".rgignore" in snap
    assert len(snap.encode("utf-8")) <= 1024

    tiny = build_startup_env_snapshot(str(repo), max_bytes=120)
    assert len(tiny.encode("utf-8")) <= 120
    assert tiny.endswith("...")


@pytest.mark.asyncio
async def test_session_first_turn_injects_and_strips_env_snapshot(tmp_path: Path) -> None:
    """SessionCore injects startup snapshot once on Turn 1 (local only) and never on Turn 2."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "feat/snap"], check=True)
    (repo / "AGENTS.md").write_text("# rules\n", encoding="utf-8")

    native = ClaudeNativeSession(_make_session(str(repo), target=ExecutionTarget.LOCAL))
    first, _ = await native._with_first_turn_prefixes("fix bug")
    second, _ = await native._with_first_turn_prefixes("follow up")

    assert first.startswith("<claude_hub_instructions>\nYou are running inside Claude Hub.")
    assert "Startup environment snapshot" in first
    assert "branch=feat/snap" in first
    assert (
        strip_guidance_block(
            first, markers=(("<claude_hub_instructions>", "</claude_hub_instructions>"),)
        )
        == "fix bug"
    )
    assert "Startup environment snapshot" not in second
    assert "<claude_hub_instructions>" not in second

    # Remote sessions must NOT inspect the local filesystem
    remote = ClaudeNativeSession(_make_session(str(repo), target=ExecutionTarget.REMOTE))
    remote_first, _ = await remote._with_first_turn_prefixes("hello remote")
    assert "Startup environment snapshot" not in remote_first


@pytest.mark.asyncio
async def test_ensure_chat_runtime_gates_quarantined_and_failed_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quarantined recovery_required or stream_failed_generation transports must return False."""
    sess = _make_session("/tmp")

    def _patch(transport: object) -> None:
        tailer = SimpleNamespace(
            native_transport=transport,
            native_error=None,
            native_started=True,
            native_ready=True,
        )
        manager = SimpleNamespace(
            ensure_started=AsyncMock(return_value=tailer),
            hard_failed=lambda _sid: False,
        )
        monkeypatch.setattr(agent_stream, "_terminal_tab_stream_session", lambda _tid: sess)
        monkeypatch.setattr(agent_stream, "_get_tab_tailer_manager", lambda: manager)

    _patch(
        SimpleNamespace(
            capabilities=lambda: StreamCapabilities(recovery_required=False),
            _stream_failed_generation=None,
            _stdout_generation=1,
        )
    )
    assert await messages.ensure_chat_runtime("tab-step2") is True

    _patch(
        SimpleNamespace(
            capabilities=lambda: StreamCapabilities(recovery_required=True),
            _stream_failed_generation=None,
            _stdout_generation=1,
        )
    )
    assert await messages.ensure_chat_runtime("tab-step2") is False

    _patch(
        SimpleNamespace(
            capabilities=lambda: StreamCapabilities(recovery_required=False),
            _stream_failed_generation=3,
            _stdout_generation=3,
        )
    )
    assert await messages.ensure_chat_runtime("tab-step2") is False

    # Reconcilable MASO transport clears _delivery_uncertain and _stream_failed_generation
    class _ReconcilableTransport:
        def __init__(self, can_reconcile: bool) -> None:
            self._can_reconcile = can_reconcile
            self._delivery_uncertain = True
            self._stream_failed_generation: int | None = 2
            self._stdout_generation = 2
            self.turn_in_flight = False

        async def _reconcile_uncertain_delivery(self) -> bool:
            if not self._can_reconcile:
                return False
            self._delivery_uncertain = False
            self._stream_failed_generation = None
            return True

        def capabilities(self) -> StreamCapabilities:
            return StreamCapabilities(recovery_required=self._delivery_uncertain)

    _patch(_ReconcilableTransport(can_reconcile=False))
    assert await messages.ensure_chat_runtime("tab-step2") is False

    _patch(_ReconcilableTransport(can_reconcile=True))
    assert await messages.ensure_chat_runtime("tab-step2") is True


@pytest.mark.asyncio
async def test_delivery_rejection_preserves_error_class_and_redacted_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """runtime/input.py must preserve submit_exception error_class + redacted detail on rejection."""
    hub_home = tmp_path / "hub"
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(hub_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(hub_home / "workspaces"))

    sess = _make_session(str(tmp_path))
    published = []

    class _FailingTransport:
        adapter_id = "maso"
        _started = True
        turn_in_flight = False
        _delivery_uncertain = False
        _needs_abort = False
        _submission_outcome_uncertain = False

        async def send_message(self, *_args, **_kwargs) -> None:
            raise ConnectionRefusedError(
                "connect refused to http://[::1]:9000 token=sk-secret1234567890"
            )

    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id=sess.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: sess,
        store=AgentStreamStore("ws-1", sess.id),
        native_transport=_FailingTransport(),  # type: ignore[arg-type]
    )

    async def _capture(ev):
        published.append(ev)

    monkeypatch.setattr(tailer, "_publish_delivery_rejection_event", _capture)

    with pytest.raises(ConnectionRefusedError):
        await tailer.send_message("hello", [], "t-err-1")

    err_events = [e for e in published if e.type == AgentStreamEventType.ERROR]
    done_events = [e for e in published if e.type == AgentStreamEventType.TURN_COMPLETED]
    assert len(err_events) == 1
    assert err_events[0].payload["error_class"] == "ConnectionRefusedError"
    assert "failed to deliver turn to provider:" in err_events[0].payload["message"]
    assert "connect refused" in err_events[0].payload["detail"]
    assert "sk-secret1234567890" not in str(err_events[0].payload)
    assert len(done_events) == 1
    assert done_events[0].payload["delivery_rejected"] is True
    assert done_events[0].payload["error_class"] == "ConnectionRefusedError"
