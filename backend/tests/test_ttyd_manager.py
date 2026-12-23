import asyncio
import errno
import importlib
import json
import logging
import os
import shlex
import socket
import stat
import subprocess
import sys
import threading
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from pytest import MonkeyPatch

from claude_hub.models import (
    AgentRuntimeStatus,
    AgentStreamEvent,
    AgentType,
    ChatMode,
    ExecutionTarget,
    RemoteProfile,
    SessionKind,
    TerminalTab,
    TerminalTabCreate,
    WorkspaceSessionRole,
)
from claude_hub.services.local_storage import document_exists, read_document, write_document
from claude_hub.services.ttyd_manager import (
    DEFAULT_CLAUDE_LAUNCH_ENV,
    ScanEntry,
    TabLimitExceededError,
    TabStartupTimeoutError,
    TTYDManager,
    TTYDProcess,
    _event_turn_ordinals,
)

ttyd_manager_module = importlib.import_module("claude_hub.services.ttyd_manager")
_REAL_IS_LOCAL_PORT_AVAILABLE = ttyd_manager_module._is_local_port_available
_LIVE_RUNTIME_HOME = Path.home() / ".claude_hub"
_LIVE_TABS_FILE = _LIVE_RUNTIME_HOME / "tabs.json"
_LIVE_ORDER_FILE = _LIVE_RUNTIME_HOME / "tab_order.json"


@pytest.fixture(autouse=True)
def _isolate_ttyd_manager_runtime_paths(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """Never read or write live ``~/.claude_hub`` tab state during unit tests.

    ``TTYDManager.__new__`` bypasses ``__init__`` but still calls module-level
    ``STATE_FILE`` / ``ORDER_FILE`` helpers. Redirect those paths for every test
    unless a case overrides them explicitly.
    """
    runtime_home = tmp_path / "claude_hub_runtime"
    runtime_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ttyd_manager_module, "_RUNTIME_HOME", runtime_home)
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", runtime_home / "tabs.json")
    monkeypatch.setattr(ttyd_manager_module, "ORDER_FILE", runtime_home / "tab_order.json")
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", runtime_home / "launch_env")


@pytest.fixture(autouse=True)
def _stub_available_ttyd_port(monkeypatch: MonkeyPatch) -> None:
    """Keep unit tests independent of host/sandbox socket permissions."""
    monkeypatch.setattr(ttyd_manager_module, "_is_local_port_available", lambda port: True)


def test_ttyd_manager_tests_use_isolated_runtime_paths() -> None:
    """Regression guard: unit tests must not target live Hub tab persistence."""
    assert ttyd_manager_module.STATE_FILE.resolve() != _LIVE_TABS_FILE.resolve()
    assert ttyd_manager_module.ORDER_FILE.resolve() != _LIVE_ORDER_FILE.resolve()
    assert _LIVE_RUNTIME_HOME.resolve() not in ttyd_manager_module.STATE_FILE.resolve().parents


def test_ensure_tab_in_order_prepends_new_tab_and_preserves_existing_order(
    monkeypatch: MonkeyPatch,
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._tab_order = ["manual-b", "manual-a"]
    saved_orders: list[list[str]] = []
    monkeypatch.setattr(
        manager, "_save_order", lambda: saved_orders.append(manager._tab_order.copy())
    )

    manager._ensure_tab_in_order("new")
    manager._ensure_tab_in_order("manual-b")

    assert manager._tab_order == ["new", "manual-b", "manual-a"]
    assert saved_orders == [["new", "manual-b", "manual-a"]]


def test_set_tab_order_preserves_position_of_tab_omitted_by_stale_payload(
    monkeypatch: MonkeyPatch,
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = cast(
        dict[str, TTYDProcess],
        {
            "new": object(),
            "manual-b": object(),
            "manual-a": object(),
        },
    )
    manager._tab_order = ["new", "manual-b", "manual-a"]
    saved_orders: list[list[str]] = []
    monkeypatch.setattr(
        manager, "_save_order", lambda: saved_orders.append(manager._tab_order.copy())
    )

    manager.set_tab_order(["manual-a", "manual-b"])

    assert manager._tab_order == ["new", "manual-a", "manual-b"]
    assert saved_orders == [["new", "manual-a", "manual-b"]]


@pytest.mark.parametrize(
    ("current_order", "submitted_order", "process_ids", "expected_order"),
    [
        (
            ["manual-a", "manual-b", "manual-c"],
            ["manual-c", "manual-a", "manual-b"],
            ["manual-a", "manual-b", "manual-c"],
            ["manual-c", "manual-a", "manual-b"],
        ),
        (
            ["new", "manual-b"],
            ["manual-a", "invalid", "manual-a", "manual-b"],
            ["untracked", "new", "manual-b", "manual-a"],
            ["new", "manual-a", "manual-b", "untracked"],
        ),
    ],
)
def test_set_tab_order_keeps_full_payload_and_filters_partial_payload(
    monkeypatch: MonkeyPatch,
    current_order: list[str],
    submitted_order: list[str],
    process_ids: list[str],
    expected_order: list[str],
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = cast(dict[str, TTYDProcess], {tab_id: object() for tab_id in process_ids})
    manager._tab_order = current_order
    saved_orders: list[list[str]] = []
    monkeypatch.setattr(
        manager, "_save_order", lambda: saved_orders.append(manager._tab_order.copy())
    )

    manager.set_tab_order(submitted_order)

    assert manager._tab_order == expected_order
    assert saved_orders == [expected_order]


def _run_coro_in_isolated_thread(coro) -> None:
    """Run an async assertion outside pytest-asyncio's shared-loop state."""
    errors = []

    def _runner() -> None:
        try:
            asyncio.run(coro)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive(), "isolated async assertion timed out"
    if errors:
        raise errors[0]


def _wrapper_script(command: str) -> str:
    wrapper_path = _wrapper_path(command)
    return open(wrapper_path, encoding="utf-8").read()


def _wrapper_path(command: str) -> str:
    parts = shlex.split(command)
    return parts[1] if parts[:1] == ["/bin/sh"] else parts[0]


def _claude_settings_path(command: str) -> str:
    parts = shlex.split(command)
    if parts[:1] == ["/bin/sh"]:
        parts = shlex.split(parts[2])
    settings_index = parts.index("--settings")
    return parts[settings_index + 1]


def test_tmux_server_probe_uses_server_scoped_command(monkeypatch: MonkeyPatch) -> None:
    calls: list[list[str]] = []
    timeouts: list[float] = []

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append(cmd)
        timeout = kwargs["timeout"]
        assert isinstance(timeout, (int, float))
        timeouts.append(float(timeout))
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(ttyd_manager_module.subprocess, "run", fake_run)

    assert ttyd_manager_module._tmux_server_running() is False
    assert calls == [ttyd_manager_module.tmux_command("show-options", "-s")]
    assert timeouts == [ttyd_manager_module._TMUX_CONTROL_TIMEOUT_SECONDS]


@pytest.mark.skipif(
    ttyd_manager_module.shutil.which("tmux") is None, reason="tmux is not installed"
)
def test_tmux_server_probe_and_cold_start_on_isolated_socket(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    socket_name = f"ch-probe-{uuid.uuid4().hex[:8]}"
    tmux_tmp = Path("/tmp") / f"ch-tmux-{uuid.uuid4().hex[:8]}"
    tmux_tmp.mkdir(mode=0o700)
    home = tmp_path / "home"
    xdg_config = tmp_path / "xdg-config"
    home.mkdir()
    xdg_config.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    monkeypatch.setenv("CLAUDE_HUB_TMUX_SOCKET", socket_name)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmux_tmp))

    def run_tmux(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ttyd_manager_module.tmux_command(*args),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

    run_tmux("kill-server")
    socket_dir = tmux_tmp / f"tmux-{os.getuid()}"
    socket_dir.mkdir(mode=0o700, exist_ok=True)
    socket_path = socket_dir / socket_name
    try:
        # Missing and stale sockets are both non-responsive, even though the
        # stale socket still exists in the filesystem.
        assert ttyd_manager_module._tmux_server_running() is False
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(socket_path))
        stale.close()
        assert socket_path.exists()
        assert ttyd_manager_module._tmux_server_running() is False
        socket_path.unlink(missing_ok=True)

        # A responsive server is live with either zero or one session.
        empty_start = run_tmux("start-server", ";", "set-option", "-s", "exit-empty", "off")
        assert empty_start.returncode == 0, empty_start.stderr
        assert ttyd_manager_module._tmux_server_running() is True
        empty_list = run_tmux("list-sessions")
        assert empty_list.returncode == 0
        assert empty_list.stdout == ""
        assert run_tmux("new-session", "-d", "-s", "existing").returncode == 0
        assert ttyd_manager_module._tmux_server_running() is True

        assert run_tmux("kill-server").returncode == 0
        assert ttyd_manager_module._tmux_server_running() is False
        assert ttyd_manager_module._ensure_tmux_server() is True
        assert run_tmux("has-session", "-t", "__tmux_server_keepalive__").returncode == 0
    finally:
        run_tmux("kill-server")
        socket_path.unlink(missing_ok=True)
        ttyd_manager_module.shutil.rmtree(tmux_tmp, ignore_errors=True)


def test_ensure_tmux_server_refreshes_launch_environment(monkeypatch: MonkeyPatch) -> None:
    calls: list[list[str]] = []
    timeouts: list[float] = []

    monkeypatch.setenv("HOME", "/Users/example")
    monkeypatch.setenv("PATH", "/opt/example/bin:/usr/bin")
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "stale-test-owner")
    monkeypatch.setattr(ttyd_manager_module, "_tmux_server_running", lambda: True)

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        timeout = kwargs["timeout"]
        assert isinstance(timeout, (int, float))
        timeouts.append(float(timeout))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ttyd_manager_module.subprocess, "run", fake_run)

    assert ttyd_manager_module._ensure_tmux_server() is True
    assert (
        ttyd_manager_module.tmux_command("set-environment", "-g", "HOME", "/Users/example") in calls
    )
    assert (
        ttyd_manager_module.tmux_command(
            "set-environment", "-g", "PATH", "/opt/example/bin:/usr/bin"
        )
        in calls
    )
    assert ttyd_manager_module.tmux_command("set-environment", "-g", "SHELL", "/bin/zsh") in calls
    assert (
        ttyd_manager_module.tmux_command("set-environment", "-gu", "PYTEST_CURRENT_TEST") in calls
    )
    assert timeouts
    assert set(timeouts) == {ttyd_manager_module._TMUX_CONTROL_TIMEOUT_SECONDS}


@pytest.mark.asyncio
async def test_cancelled_tmux_ensure_reaps_launcher_before_owned_session_cleanup(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A cancelled ensure cannot create its owned tmux session after rollback."""
    started = tmp_path / "launcher-started"
    release = tmp_path / "launcher-release"
    late_effect = tmp_path / "launcher-late-effect"
    launcher = tmp_path / "delayed_launcher.py"
    launcher.write_text(
        "import os, pathlib, sys, time\n"
        "started = pathlib.Path(sys.argv[1])\n"
        "release = pathlib.Path(sys.argv[2])\n"
        "late_effect = pathlib.Path(sys.argv[3])\n"
        "temporary = started.with_name(started.name + '.tmp')\n"
        "temporary.write_text(str(os.getpid()))\n"
        "os.replace(temporary, started)\n"
        "while not release.exists():\n"
        "    time.sleep(0.02)\n"
        "late_effect.write_text('late')\n"
    )
    toy_command = (sys.executable, str(launcher), str(started), str(release), str(late_effect))
    killed_sessions: list[str] = []
    launcher_process: asyncio.subprocess.Process | None = None
    spawn_started = False
    real_create_subprocess_exec = asyncio.create_subprocess_exec

    async def tracked_create_subprocess_exec(*args, **kwargs):
        nonlocal launcher_process, spawn_started
        assert tuple(args) == expected_command, "unexpected subprocess in toy launcher test"
        assert not spawn_started, "the test toy launcher was spawned more than once"
        spawn_started = True
        launcher_process = await real_create_subprocess_exec(*args, **kwargs)
        return launcher_process

    async def fake_session_exists(session_name: str) -> bool:
        return False

    async def fake_kill_session(session_name: str) -> None:
        assert launcher_process is not None
        assert launcher_process.returncode is not None
        with pytest.raises(ProcessLookupError):
            os.kill(launcher_process.pid, 0)
        killed_sessions.append(session_name)

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", fake_session_exists)
    monkeypatch.setattr(ttyd_manager_module, "_tmux_kill_session", fake_kill_session)
    monkeypatch.setattr(ttyd_manager_module, "_ensure_tmux_server", lambda: None)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", tracked_create_subprocess_exec
    )
    monkeypatch.setattr(ttyd_manager_module, "tmux_command", lambda *args: list(toy_command))
    process = TTYDProcess(
        tab_id="owned-launcher",
        port=12009,
        name="Owned launcher",
        shell="/bin/sh",
        cwd=str(tmp_path),
        agent_type=AgentType.TERMINAL,
    )
    expected_command = toy_command + ("-c", str(tmp_path), "--", process._with_env(process.shell))
    ensure_task = asyncio.create_task(process.ensure_tmux_session())
    try:
        async with asyncio.timeout(15.0):
            while not started.exists() or launcher_process is None:
                if ensure_task.done():
                    await ensure_task
                    raise AssertionError("ensure finished before the toy launcher became ready")
                await asyncio.sleep(0.02)
        assert launcher_process is not None
        assert int(started.read_text()) == launcher_process.pid
        ensure_task.cancel()
        done, _ = await asyncio.wait({ensure_task}, timeout=8.0)
        assert ensure_task in done, "cancelled tmux ensure did not finish bounded rollback"
        with pytest.raises(asyncio.CancelledError):
            ensure_task.result()
        # The launcher is reaped before this release can permit a late effect.
        release.write_text("release")
        assert late_effect.exists() is False
        assert killed_sessions == [process.tmux_session]
    finally:
        primary_error = sys.exc_info()[1]
        cleanup_errors: list[str] = []
        if not ensure_task.done():
            ensure_task.cancel()
        await asyncio.wait({ensure_task}, timeout=8.0)
        # Never release a live toy during failure cleanup.
        if launcher_process is not None and launcher_process.returncode is None:
            with suppress(ProcessLookupError):
                launcher_process.terminate()
            launcher_wait = asyncio.create_task(launcher_process.wait())
            launcher_done, _ = await asyncio.wait({launcher_wait}, timeout=2.0)
            if launcher_wait not in launcher_done:
                with suppress(ProcessLookupError):
                    launcher_process.kill()
                launcher_done, _ = await asyncio.wait({launcher_wait}, timeout=2.0)
            if launcher_wait not in launcher_done:
                launcher_wait.cancel()
                cancelled, _ = await asyncio.wait({launcher_wait}, timeout=1.0)
                cleanup_errors.append("toy launcher was not reaped after SIGKILL")
                if launcher_wait not in cancelled:
                    cleanup_errors.append("toy launcher wait task remained pending")
            else:
                try:
                    launcher_wait.result()
                except BaseException as error:
                    cleanup_errors.append(f"toy launcher wait failed: {error!r}")
        if not ensure_task.done():
            ensure_task.cancel()
            await asyncio.wait({ensure_task}, timeout=2.0)
        if not ensure_task.done():
            cleanup_errors.append("ensure task remained pending after toy cleanup")
        else:
            try:
                ensure_task.result()
            except asyncio.CancelledError:
                pass
            except BaseException as error:
                if error is not primary_error:
                    cleanup_errors.append(f"ensure task cleanup failed: {error!r}")
        if launcher_process is not None and launcher_process.returncode is None:
            cleanup_errors.append("toy launcher remained live after cleanup")
        if cleanup_errors:
            detail = "test-owned cleanup failed: " + "; ".join(cleanup_errors)
            if primary_error is not None:
                primary_error.add_note(detail)
            else:
                pytest.fail(detail)


@pytest.mark.asyncio
async def test_ensure_tmux_preserves_preexisting_session(monkeypatch: MonkeyPatch) -> None:
    killed_sessions: list[str] = []

    async def fake_session_exists(session_name: str) -> bool:
        return True

    async def unexpected_spawn(*args: object, **kwargs: object) -> None:
        pytest.fail("pre-existing tmux sessions must not launch a creator process")

    async def fake_kill_session(session_name: str) -> None:
        killed_sessions.append(session_name)

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", fake_session_exists)
    monkeypatch.setattr(ttyd_manager_module.asyncio, "create_subprocess_exec", unexpected_spawn)
    monkeypatch.setattr(ttyd_manager_module, "_tmux_kill_session", fake_kill_session)
    process = TTYDProcess(
        tab_id="preexisting-session",
        port=12008,
        name="Pre-existing",
        shell="/bin/sh",
        agent_type=AgentType.TERMINAL,
    )

    assert await process.ensure_tmux_session() is False
    assert killed_sessions == []


def test_get_next_port_skips_existing_listener(monkeypatch: MonkeyPatch) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12000
    checked: list[int] = []

    def fake_is_available(port: int) -> bool:
        checked.append(port)
        return port not in {12000, 12001, 12002}

    monkeypatch.setattr(ttyd_manager_module, "_is_local_port_available", fake_is_available)

    assert manager._get_next_port() == 12003
    assert manager._next_port == 12004
    assert checked == [12000, 12001, 12002, 12003]


def test_manager_init_defers_tmux_probe_until_lifespan(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Import-time manager construction must not block before the instance lock."""
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", tmp_path / "tabs.json")
    monkeypatch.setattr(ttyd_manager_module, "ORDER_FILE", tmp_path / "order.json")

    def _unexpected_tmux_probe() -> bool:
        raise AssertionError("tmux must be probed only after backend ownership is acquired")

    monkeypatch.setattr(ttyd_manager_module, "_ensure_tmux_server", _unexpected_tmux_probe)

    manager = TTYDManager()

    assert manager.processes == {}


def test_get_next_port_raises_when_port_range_is_exhausted(
    monkeypatch: MonkeyPatch,
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = ttyd_manager_module._MAX_TCP_PORT
    monkeypatch.setattr(ttyd_manager_module, "_is_local_port_available", lambda port: False)

    with pytest.raises(RuntimeError, match="No available ttyd ports remain"):
        manager._get_next_port()

    assert manager._next_port == ttyd_manager_module._MAX_TCP_PORT + 1


def test_get_next_port_can_allocate_max_tcp_port(monkeypatch: MonkeyPatch) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = ttyd_manager_module._MAX_TCP_PORT
    monkeypatch.setattr(ttyd_manager_module, "_is_local_port_available", lambda port: True)

    assert manager._get_next_port() == ttyd_manager_module._MAX_TCP_PORT
    assert manager._next_port == ttyd_manager_module._MAX_TCP_PORT + 1


def test_local_port_available_propagates_non_collision_bind_error(
    monkeypatch: MonkeyPatch,
) -> None:
    class DeniedSocket:
        def __enter__(self) -> "DeniedSocket":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def bind(self, address: tuple[str, int]) -> None:
            raise OSError(errno.EACCES, "permission denied")

    monkeypatch.setattr(
        ttyd_manager_module, "_is_local_port_available", _REAL_IS_LOCAL_PORT_AVAILABLE
    )
    monkeypatch.setattr(ttyd_manager_module.socket, "socket", lambda *args: DeniedSocket())

    with pytest.raises(OSError) as exc_info:
        ttyd_manager_module._is_local_port_available(12000)

    assert exc_info.value.errno == errno.EACCES


@pytest.mark.asyncio
@pytest.mark.parametrize("tmux_created", [False, True])
async def test_create_tab_start_failure_stops_unpersisted_process(
    monkeypatch: MonkeyPatch, tmp_path: Path, tmux_created: bool
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12010
    manager.processes = {}
    manager._tab_order = []
    stopped: list[tuple[str, bool]] = []

    async def fake_start(self: TTYDProcess) -> None:
        raise RuntimeError("start interrupted")

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return tmux_created

    async def fake_stop(self: TTYDProcess, kill_tmux: bool = False) -> None:
        stopped.append((self.tab_id, kill_tmux))

    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(TTYDProcess, "stop", fake_stop)

    with pytest.raises(RuntimeError, match="start interrupted"):
        await manager.create_tab(
            name="Cancelled tab",
            shell="/bin/zsh",
            cwd=str(tmp_path),
            agent_type=AgentType.TERMINAL,
        )

    assert [kill_tmux for _, kill_tmux in stopped] == ([False, True] if tmux_created else [False])
    assert manager.processes == {}
    assert manager._tab_order == []


@pytest.mark.asyncio
async def test_create_tab_tmux_ensure_timeout_rolls_back_owned_resources(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A client-independent deadline covers the unregistered tmux create wait."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12014
    manager.processes = {}
    manager._tab_order = []
    ensure_cancelled = asyncio.Event()
    stopped: list[bool] = []

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        try:
            await asyncio.Event().wait()
        finally:
            ensure_cancelled.set()
        raise AssertionError("unreachable after cancellation")

    async def fake_start(self: TTYDProcess) -> None:
        pytest.fail("ttyd must not start after tmux creation times out")

    async def fake_stop(self: TTYDProcess, kill_tmux: bool = False) -> None:
        stopped.append(kill_tmux)

    monkeypatch.setattr(ttyd_manager_module, "_TAB_CREATE_STARTUP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(TTYDProcess, "stop", fake_stop)

    with pytest.raises(TabStartupTimeoutError, match="timed out after 0.01s"):
        await manager.create_tab(
            name="proxy-ab-controlled",
            cwd=str(tmp_path),
            agent_type=AgentType.CODEX,
            session_kind=SessionKind.CHAT,
            env={"CODEX_MODEL": "example-model-dedfefd51120"},
        )

    assert ensure_cancelled.is_set()
    assert stopped == [False]
    assert manager.processes == {}
    assert manager._tab_order == []


@pytest.mark.asyncio
async def test_create_tab_ttyd_start_timeout_rolls_back_owned_resources(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """The same deadline covers ttyd startup after tmux has been created."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12015
    manager.processes = {}
    manager._tab_order = []
    start_cancelled = asyncio.Event()
    stopped: list[bool] = []

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return True

    async def fake_start(self: TTYDProcess) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            start_cancelled.set()

    async def fake_stop(self: TTYDProcess, kill_tmux: bool = False) -> None:
        stopped.append(kill_tmux)

    monkeypatch.setattr(ttyd_manager_module, "_TAB_CREATE_STARTUP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(TTYDProcess, "stop", fake_stop)

    with pytest.raises(TabStartupTimeoutError, match="timed out after 0.01s"):
        await manager.create_tab(
            name="Timed out ttyd",
            shell="/bin/zsh",
            cwd=str(tmp_path),
            agent_type=AgentType.TERMINAL,
        )

    assert start_cancelled.is_set()
    assert stopped == [True]
    assert manager.processes == {}
    assert manager._tab_order == []


@pytest.mark.asyncio
@pytest.mark.skipif(
    ttyd_manager_module.shutil.which("tmux") is None
    or ttyd_manager_module.shutil.which("ttyd") is None,
    reason="tmux and ttyd are required",
)
async def test_real_cold_create_success_cleans_owned_resources(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    socket_name = f"ch-ok-{uuid.uuid4().hex[:8]}"
    tmux_tmp = Path("/tmp") / f"ch-tmux-{uuid.uuid4().hex[:8]}"
    tmux_tmp.mkdir(mode=0o700)
    home = tmp_path / "home"
    xdg_config = tmp_path / "xdg-config"
    home.mkdir()
    xdg_config.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    monkeypatch.setenv("CLAUDE_HUB_TMUX_SOCKET", socket_name)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmux_tmp))
    monkeypatch.setattr(
        ttyd_manager_module, "_is_local_port_available", _REAL_IS_LOCAL_PORT_AVAILABLE
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(ttyd_manager_module.settings, "ttyd_base_port", port)
    manager = TTYDManager()
    tab_id: str | None = None

    try:
        tab = await manager.create_tab(
            name="Real cold success",
            shell="/bin/sh",
            cwd=str(tmp_path),
            agent_type=AgentType.TERMINAL,
        )
        tab_id = tab.id
        process = manager.processes[tab.id]
        assert process.process is not None
        assert process.process.returncode is None
        assert (
            subprocess.run(
                ttyd_manager_module.tmux_command("has-session", "-t", process.tmux_session),
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )

        assert await manager.delete_tab(tab.id) is True
        tab_id = None
        assert manager.processes == {}
        assert manager._tab_order == []
        assert _REAL_IS_LOCAL_PORT_AVAILABLE(port) is True
        assert (
            subprocess.run(
                ttyd_manager_module.tmux_command("has-session", "-t", "__tmux_server_keepalive__"),
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
    finally:
        if tab_id is not None:
            await manager.delete_tab(tab_id)
        subprocess.run(
            ttyd_manager_module.tmux_command("kill-server"), capture_output=True, check=False
        )
        ttyd_manager_module.shutil.rmtree(tmux_tmp, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.skipif(
    ttyd_manager_module.shutil.which("tmux") is None, reason="tmux is not installed"
)
async def test_real_cold_create_failure_rolls_back_owned_resources(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    socket_name = f"ch-fail-{uuid.uuid4().hex[:8]}"
    tmux_tmp = Path("/tmp") / f"ch-tmux-{uuid.uuid4().hex[:8]}"
    tmux_tmp.mkdir(mode=0o700)
    home = tmp_path / "home"
    xdg_config = tmp_path / "xdg-config"
    home.mkdir()
    xdg_config.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    monkeypatch.setenv("CLAUDE_HUB_TMUX_SOCKET", socket_name)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmux_tmp))
    monkeypatch.setattr(
        ttyd_manager_module, "_is_local_port_available", _REAL_IS_LOCAL_PORT_AVAILABLE
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(ttyd_manager_module.settings, "ttyd_base_port", port)
    monkeypatch.setattr(ttyd_manager_module.settings, "ttyd_path", str(tmp_path / "missing-ttyd"))
    manager = TTYDManager()

    try:
        with pytest.raises(FileNotFoundError):
            await manager.create_tab(
                name="Real cold failure",
                shell="/bin/sh",
                cwd=str(tmp_path),
                agent_type=AgentType.TERMINAL,
            )

        listed = subprocess.run(
            ttyd_manager_module.tmux_command("list-sessions", "-F", "#{session_name}"),
            capture_output=True,
            text=True,
            check=False,
        )
        assert listed.returncode == 0
        assert set(listed.stdout.splitlines()) == {"__tmux_server_keepalive__"}
        assert manager.processes == {}
        assert manager._tab_order == []
        assert _REAL_IS_LOCAL_PORT_AVAILABLE(port) is True
    finally:
        subprocess.run(
            ttyd_manager_module.tmux_command("kill-server"), capture_output=True, check=False
        )
        ttyd_manager_module.shutil.rmtree(tmux_tmp, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.skipif(
    ttyd_manager_module.shutil.which("tmux") is None
    or ttyd_manager_module.shutil.which("ttyd") is None,
    reason="tmux and ttyd are required",
)
async def test_real_cold_create_cancellation_rolls_back_owned_resources(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    socket_name = f"ch-cancel-{uuid.uuid4().hex[:8]}"
    tmux_tmp = Path("/tmp") / f"ch-tmux-{uuid.uuid4().hex[:8]}"
    tmux_tmp.mkdir(mode=0o700)
    home = tmp_path / "home"
    xdg_config = tmp_path / "xdg-config"
    home.mkdir()
    xdg_config.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    monkeypatch.setenv("CLAUDE_HUB_TMUX_SOCKET", socket_name)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmux_tmp))
    monkeypatch.setattr(
        ttyd_manager_module, "_is_local_port_available", _REAL_IS_LOCAL_PORT_AVAILABLE
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(ttyd_manager_module.settings, "ttyd_base_port", port)
    manager = TTYDManager()
    create_task = asyncio.create_task(
        manager.create_tab(
            name="Real cold cancellation",
            shell="/bin/sh",
            cwd=str(tmp_path),
            agent_type=AgentType.TERMINAL,
        )
    )
    owned_session = ""

    try:
        for _ in range(200):
            listed = subprocess.run(
                ttyd_manager_module.tmux_command("list-sessions", "-F", "#{session_name}"),
                capture_output=True,
                text=True,
                check=False,
            )
            owned = [
                name
                for name in listed.stdout.splitlines()
                if name.startswith(ttyd_manager_module.TMUX_SESSION_PREFIX)
                and name != "__tmux_server_keepalive__"
            ]
            if owned:
                owned_session = owned[0]
                break
            await asyncio.sleep(0.01)
        assert owned_session

        create_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await create_task

        assert (
            subprocess.run(
                ttyd_manager_module.tmux_command("has-session", "-t", owned_session),
                capture_output=True,
                check=False,
            ).returncode
            != 0
        )
        assert (
            subprocess.run(
                ttyd_manager_module.tmux_command("has-session", "-t", "__tmux_server_keepalive__"),
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
        assert manager.processes == {}
        assert manager._tab_order == []
        assert _REAL_IS_LOCAL_PORT_AVAILABLE(port) is True
    finally:
        if not create_task.done():
            create_task.cancel()
            with suppress(asyncio.CancelledError):
                await create_task
        subprocess.run(
            ttyd_manager_module.tmux_command("kill-server"), capture_output=True, check=False
        )
        ttyd_manager_module.shutil.rmtree(tmux_tmp, ignore_errors=True)


@pytest.mark.asyncio
async def test_create_tab_cancellation_shields_unpersisted_process_cleanup(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12011
    manager.processes = {}
    manager._tab_order = []
    start_entered = asyncio.Event()
    cleanup_completed = asyncio.Event()
    stopped: list[tuple[str, bool]] = []

    async def fake_start(self: TTYDProcess) -> None:
        start_entered.set()
        await asyncio.Event().wait()

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return True

    async def fake_stop(self: TTYDProcess, kill_tmux: bool = False) -> None:
        await asyncio.sleep(0)
        stopped.append((self.tab_id, kill_tmux))
        cleanup_completed.set()

    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(TTYDProcess, "stop", fake_stop)

    create_task = asyncio.create_task(
        manager.create_tab(
            name="Cancelled tab",
            shell="/bin/zsh",
            cwd=str(tmp_path),
            agent_type=AgentType.TERMINAL,
        )
    )
    await start_entered.wait()
    create_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await create_task

    assert cleanup_completed.is_set()
    assert len(stopped) == 1
    assert stopped[0][1] is True
    assert manager.processes == {}
    assert manager._tab_order == []


@pytest.mark.asyncio
async def test_create_tab_repeated_cancellation_waits_for_cleanup(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12012
    manager.processes = {}
    manager._tab_order = []
    start_entered = asyncio.Event()
    cleanup_entered = asyncio.Event()
    allow_cleanup = asyncio.Event()
    cleanup_completed = asyncio.Event()

    async def fake_start(self: TTYDProcess) -> None:
        start_entered.set()
        await asyncio.Event().wait()

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return True

    async def fake_stop(self: TTYDProcess, kill_tmux: bool = False) -> None:
        assert kill_tmux is True
        cleanup_entered.set()
        await allow_cleanup.wait()
        cleanup_completed.set()

    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(TTYDProcess, "stop", fake_stop)

    create_task = asyncio.create_task(
        manager.create_tab(
            name="Repeatedly cancelled tab",
            shell="/bin/zsh",
            cwd=str(tmp_path),
            agent_type=AgentType.TERMINAL,
        )
    )
    await start_entered.wait()
    create_task.cancel()
    await cleanup_entered.wait()
    create_task.cancel()
    await asyncio.sleep(0)

    assert not create_task.done()
    assert not cleanup_completed.is_set()

    allow_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await create_task
    assert cleanup_completed.is_set()


@pytest.mark.asyncio
async def test_create_tab_cancellation_during_tmux_creation_preserves_ownership(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12013
    manager.processes = {}
    manager._tab_order = []
    ensure_entered = asyncio.Event()
    allow_ensure = asyncio.Event()
    stopped: list[bool] = []

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        ensure_entered.set()
        await allow_ensure.wait()
        return True

    async def fake_start(self: TTYDProcess) -> None:
        pytest.fail("ttyd must not start after cancellation during tmux creation")

    async def fake_stop(self: TTYDProcess, kill_tmux: bool = False) -> None:
        stopped.append(kill_tmux)

    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(TTYDProcess, "stop", fake_stop)

    create_task = asyncio.create_task(
        manager.create_tab(
            name="Cancelled during tmux create",
            shell="/bin/zsh",
            cwd=str(tmp_path),
            agent_type=AgentType.TERMINAL,
        )
    )
    await ensure_entered.wait()
    create_task.cancel()
    await asyncio.sleep(0)
    assert not create_task.done()

    allow_ensure.set()
    with pytest.raises(asyncio.CancelledError):
        await create_task

    assert stopped == [True]


@pytest.mark.asyncio
async def test_create_tab_retries_when_allocated_port_is_claimed(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12020
    manager.processes = {}
    manager._tab_order = []
    attempted_ports: list[int] = []
    stopped: list[tuple[int, bool]] = []
    availability_checks: list[int] = []

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return True

    async def fake_start(self: TTYDProcess) -> None:
        attempted_ports.append(self.port)
        if len(attempted_ports) == 1:
            raise RuntimeError("ttyd failed to start")
        self.is_active = True

    async def fake_stop(self: TTYDProcess, kill_tmux: bool = False) -> None:
        stopped.append((self.port, kill_tmux))

    def fake_is_available(port: int) -> bool:
        availability_checks.append(port)
        return port != 12020 or availability_checks.count(12020) == 1

    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(TTYDProcess, "stop", fake_stop)
    monkeypatch.setattr(ttyd_manager_module, "_is_local_port_available", fake_is_available)
    monkeypatch.setattr(manager, "_save_state", lambda: None)
    monkeypatch.setattr(manager, "_save_order", lambda: None)
    monkeypatch.setattr(manager, "_schedule_codex_discovery", lambda process: None)

    tab = await manager.create_tab(
        name="Raced port",
        shell="/bin/zsh",
        cwd=str(tmp_path),
        agent_type=AgentType.TERMINAL,
    )

    assert attempted_ports == [12020, 12021]
    assert availability_checks == [12020, 12020, 12021]
    assert stopped == [(12020, False)]
    assert tab.port == 12021
    assert manager.processes[tab.id].port == 12021


def test_codex_tab_uses_codex_command() -> None:
    process = TTYDProcess(
        tab_id="tab-codex-normal",
        port=12345,
        name="Codex",
        agent_type=AgentType.CODEX,
    )

    assert process.shell == "codex"
    last = process._build_ttyd_command(session_exists=False)[-1]
    assert last.endswith("codex")
    # The protected wrapper carries the tab id so the agent can self-identify.
    assert "export CLAUDE_HUB_TAB_ID=tab-codex-normal" in _wrapper_script(last)


def test_tab_session_kind_defaults_to_terminal_and_round_trips() -> None:
    legacy = TTYDProcess(
        tab_id="legacy-tab",
        port=12346,
        name="Legacy",
        agent_type=AgentType.CLAUDE,
    )
    chat = TTYDProcess(
        tab_id="chat-tab",
        port=12347,
        name="Agent",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        chat_mode=ChatMode.PLAN,
    )

    assert legacy.session_kind == SessionKind.TERMINAL
    assert legacy.to_dict()["session_kind"] == "terminal"
    assert legacy.to_schema().session_kind == SessionKind.TERMINAL
    assert chat.session_kind == SessionKind.CHAT
    assert chat.to_dict()["session_kind"] == "chat"
    assert chat.to_schema().session_kind == SessionKind.CHAT
    assert chat.chat_mode == ChatMode.PLAN
    assert chat.to_dict()["chat_mode"] == "plan"
    assert chat.to_schema().chat_mode == ChatMode.PLAN


def test_structured_chat_session_rejects_plain_terminal_provider() -> None:
    with pytest.raises(ValueError, match="Chat sessions require"):
        TerminalTabCreate(
            name="Invalid Agent",
            agent_type=AgentType.TERMINAL,
            session_kind=SessionKind.CHAT,
        )


def test_new_session_contract_rejects_retired_agent_kind() -> None:
    with pytest.raises(ValueError, match="session_kind"):
        TerminalTabCreate(
            name="Retired kind",
            agent_type=AgentType.CLAUDE,
            session_kind=cast(SessionKind, "agent"),
        )


def test_terminal_session_rejects_chat_mode() -> None:
    with pytest.raises(ValueError, match="only available for Chat"):
        TerminalTabCreate(
            name="Invalid Terminal Plan",
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.TERMINAL,
            chat_mode=ChatMode.PLAN,
        )


@pytest.mark.asyncio
async def test_direct_cursor_chat_uses_native_transport(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Direct user CHAT cursor tabs use the native ProviderSession transport
    (not the legacy terminal_transcript mode). The native transport owns the
    Cursor process and produces the structured stream."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12348
    manager.processes = {}
    manager._tab_order = []

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return True

    async def fake_start(self: TTYDProcess) -> None:
        self.is_active = True

    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(manager, "_save_state", lambda: None)
    monkeypatch.setattr(manager, "_save_order", lambda: None)
    monkeypatch.setattr(manager, "_schedule_codex_discovery", lambda process: None)

    tab = await manager.create_tab(
        name="Cursor Agent",
        cwd=str(tmp_path),
        agent_type=AgentType.CURSOR,
        session_kind=SessionKind.CHAT,
    )

    process = manager.processes[tab.id]
    assert process.cursor_transport == "native"


@pytest.mark.asyncio
async def test_cursor_terminal_session_keeps_native_terminal_transport(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12349
    manager.processes = {}
    manager._tab_order = []

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return True

    async def fake_start(self: TTYDProcess) -> None:
        self.is_active = True

    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(manager, "_save_state", lambda: None)
    monkeypatch.setattr(manager, "_save_order", lambda: None)
    monkeypatch.setattr(manager, "_schedule_codex_discovery", lambda process: None)

    tab = await manager.create_tab(
        name="Cursor Terminal",
        cwd=str(tmp_path),
        agent_type=AgentType.CURSOR,
        session_kind=SessionKind.TERMINAL,
    )

    assert manager.processes[tab.id].cursor_transport == "terminal"


@pytest.mark.asyncio
async def test_direct_cursor_chat_without_cwd_uses_native_transport(
    monkeypatch: MonkeyPatch,
) -> None:
    """A Cursor Chat tab created without an explicit cwd still uses the native
    transport.

    The frontend renders every ``session_kind=chat`` tab as a native
    structured surface, so the backend must promote Cursor Chat tabs to
    ``native`` regardless of cwd. The native ``ProviderSession`` spawns with
    ``cwd=None`` (inheriting the backend cwd), so the old ``and cwd`` guard —
    a leftover from the retired ``terminal_transcript`` mode, which needed a
    cwd to locate the transcript file — must not gate the promotion.
    """
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12351
    manager.processes = {}
    manager._tab_order = []

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return True

    async def fake_start(self: TTYDProcess) -> None:
        self.is_active = True

    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(manager, "_save_state", lambda: None)
    monkeypatch.setattr(manager, "_save_order", lambda: None)
    monkeypatch.setattr(manager, "_schedule_codex_discovery", lambda process: None)

    tab = await manager.create_tab(
        name="Cursor Chat No Cwd",
        agent_type=AgentType.CURSOR,
        session_kind=SessionKind.CHAT,
    )

    assert manager.processes[tab.id].cursor_transport == "native"


def test_restore_promotes_stale_terminal_cursor_chat_to_native(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A Cursor Chat tab persisted with the raw ``terminal`` transport is
    healed to ``native`` on state restore.

    Older rows (e.g. tabs created before the native promotion, or while the
    ``and cwd`` guard skipped promotion) carry ``cursor_transport="terminal"``
    in ``tabs.json``. The restore path must re-run the Chat promotion so the
    tab does not fail closed in the adapter registry after a backend restart.
    A Cursor *Terminal* tab must keep the raw ``terminal`` transport.
    """
    tabs_state = [
        {
            "id": "aaaaaaaa11111111",
            "port": 12360,
            "name": "Cursor Chat Stale",
            "shell": None,
            "cwd": None,
            "created_at": "2026-09-01T00:00:00",
            "solo_mode": False,
            "agent_type": "cursor",
            "session_kind": "chat",
            "chat_mode": "default",
            "target": "local",
            "remote_profile_id": None,
            "remote_cwd": None,
            "remote_reconnect": True,
            "remote_forward_port": None,
            "env": {},
            "workspace_id": None,
            "workspace_name": None,
            "workspace_role": None,
            "agent_session_id": None,
            "agent_session_id_verified": False,
            "resume_quarantined": False,
            "shell_explicitly_provided": None,
            "cursor_transport": "terminal",
            "cursor_data_dir": None,
            "cursor_cli_version": None,
            "cursor_transcript_path": None,
            "cursor_transcript_schema": None,
        },
        {
            "id": "bbbbbbbb22222222",
            "port": 12361,
            "name": "Cursor Terminal Raw",
            "shell": None,
            "cwd": None,
            "created_at": "2026-09-01T00:00:00",
            "solo_mode": False,
            "agent_type": "cursor",
            "session_kind": "terminal",
            "chat_mode": "default",
            "target": "local",
            "remote_profile_id": None,
            "remote_cwd": None,
            "remote_reconnect": True,
            "remote_forward_port": None,
            "env": {},
            "workspace_id": None,
            "workspace_name": None,
            "workspace_role": None,
            "agent_session_id": None,
            "agent_session_id_verified": False,
            "resume_quarantined": False,
            "shell_explicitly_provided": None,
            "cursor_transport": "terminal",
            "cursor_data_dir": None,
            "cursor_cli_version": None,
            "cursor_transcript_path": None,
            "cursor_transcript_schema": None,
        },
    ]
    ttyd_manager_module.STATE_FILE.write_text(json.dumps(tabs_state))

    manager = TTYDManager()

    assert manager.processes["aaaaaaaa11111111"].cursor_transport == "native"
    assert manager.processes["bbbbbbbb22222222"].cursor_transport == "terminal"


@pytest.mark.asyncio
async def test_managed_workspace_tab_defaults_terminal_and_accepts_explicit_chat(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Existing managed callers keep Terminal; explicit Chat uses a headless tab."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12350
    manager.processes = {}
    manager._tab_order = []

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return True

    async def fake_start(self: TTYDProcess) -> None:
        self.is_active = True

    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(manager, "_save_state", lambda: None)
    monkeypatch.setattr(manager, "_save_order", lambda: None)
    monkeypatch.setattr(manager, "_schedule_codex_discovery", lambda process: None)

    # Workspace-managed Claude tab with no explicit session_kind → stays TERMINAL
    # so the orchestrator's task runner keeps raw TUI control-plane access.
    tab = await manager.create_tab(
        name="Managed Claude",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        workspace_id="workspace-1",
        workspace_role=WorkspaceSessionRole.ORCHESTRATOR,
    )

    assert tab.session_kind == SessionKind.TERMINAL

    # An explicit SessionKind.CHAT (direct user Chat tab) is honored.
    chat_tab = await manager.create_tab(
        name="User Chat",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        workspace_id="workspace-1",
        session_kind=SessionKind.CHAT,
    )

    assert chat_tab.session_kind == SessionKind.CHAT

    direct_process = manager.processes[chat_tab.id]
    metadata_before = direct_process.to_dict()
    with pytest.raises(ValueError, match="Direct Chat tabs cannot become managed Chat"):
        manager.set_tab_workspace_metadata(
            chat_tab.id,
            "workspace-1",
            "Workspace One",
            WorkspaceSessionRole.WORKER,
            managed_session_id="managed-existing",
        )
    assert direct_process.to_dict() == metadata_before
    assert manager.set_tab_chat_mode(chat_tab.id, ChatMode.PLAN.value)

    managed_chat_tab = await manager.create_tab(
        name="Managed Chat",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        workspace_id="workspace-1",
        workspace_role=WorkspaceSessionRole.WORKER,
        session_kind=SessionKind.CHAT,
        managed_session_id="managed-new",
    )
    assert managed_chat_tab.session_kind == SessionKind.CHAT
    assert managed_chat_tab.managed_session_id == "managed-new"
    assert managed_chat_tab.is_active is False
    assert manager.processes[managed_chat_tab.id].process is None
    assert manager.set_tab_workspace_metadata(
        managed_chat_tab.id,
        "workspace-1",
        "Workspace One",
        WorkspaceSessionRole.WORKER,
        managed_session_id="managed-new",
    )

    for managed_tab in (tab, managed_chat_tab):
        with pytest.raises(ValueError, match="direct top-level Chat tabs"):
            manager.set_tab_chat_mode(managed_tab.id, ChatMode.PLAN.value)


def test_non_solo_codex_initial_launch_translates_model_and_keeps_env_wrapper(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    process = TTYDProcess(
        tab_id="tab-codex-model-fresh",
        port=12344,
        name="Codex Model Fresh",
        agent_type=AgentType.CODEX,
        solo_mode=False,
        env={"CODEX_MODEL": "gpt-5.6-codex", "FEATURE_FLAG": "1"},
    )

    launch = process._build_ttyd_command(session_exists=False)[-1]
    parts = shlex.split(launch)

    assert parts[:2] == ["/bin/sh", str(tmp_path / "tab-codex-model-fresh.sh")]
    assert parts[2] == "codex --model gpt-5.6-codex"
    wrapper = _wrapper_script(launch)
    assert "export CODEX_MODEL=gpt-5.6-codex" in wrapper
    assert "export FEATURE_FLAG=1" in wrapper
    assert "--ask-for-approval" not in parts[2]
    assert "--sandbox" not in parts[2]


def test_non_solo_codex_recover_translates_model_and_keeps_env_wrapper(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    pinned = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    monkeypatch.setattr(
        ttyd_manager_module,
        "_codex_id_exists",
        lambda sid, cwd=None: sid == pinned and cwd == "/workspace",
    )
    process = TTYDProcess(
        tab_id="tab-codex-model-recover",
        port=12343,
        name="Codex Model Recover",
        agent_type=AgentType.CODEX,
        solo_mode=False,
        cwd="/workspace",
        from_persisted_state=True,
        agent_session_id=pinned,
        env={"CODEX_MODEL": "gpt-5.6-codex", "FEATURE_FLAG": "1"},
    )

    launch = process._build_ttyd_command(session_exists=False)[-1]
    parts = shlex.split(launch)

    assert parts[:2] == ["/bin/sh", str(tmp_path / "tab-codex-model-recover.sh")]
    assert parts[2] == (
        f"codex resume {pinned} --model gpt-5.6-codex " "|| codex --model gpt-5.6-codex"
    )
    wrapper = _wrapper_script(launch)
    assert "export CODEX_MODEL=gpt-5.6-codex" in wrapper
    assert "export FEATURE_FLAG=1" in wrapper
    assert "--ask-for-approval" not in parts[2]
    assert "--sandbox" not in parts[2]


def test_codex_solo_mode_command(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/zsh")
    process = TTYDProcess(
        tab_id="tab-codex-solo",
        port=12346,
        name="Codex Solo",
        solo_mode=True,
        agent_type=AgentType.CODEX,
    )

    cmd = process._build_ttyd_command(session_exists=False)

    assert cmd[-3:-1] == ["/bin/zsh", "-c"]
    last = cmd[-1]
    assert "export CLAUDE_HUB_TAB_ID=tab-codex-solo" in _wrapper_script(last)
    assert last.endswith("; exec /bin/zsh")
    assert shlex.split(last.removesuffix("; exec /bin/zsh"))[2] == (
        "codex --ask-for-approval never --sandbox danger-full-access"
    )


def test_codex_solo_mode_reattaches_existing_tmux_session() -> None:
    process = TTYDProcess(
        tab_id="tab-codex-existing",
        port=12347,
        name="Codex Existing",
        solo_mode=True,
        agent_type=AgentType.CODEX,
    )

    last = process._build_ttyd_command(session_exists=True)[-1]
    assert last.endswith("codex")
    assert "export CLAUDE_HUB_TAB_ID=tab-codex-existing" in _wrapper_script(last)


def test_custom_env_is_injected_and_serialized() -> None:
    process = TTYDProcess(
        tab_id="tab-env",
        port=12348,
        name="Env Tab",
        agent_type=AgentType.TERMINAL,
        env={"HTTP_PROXY": "http://127.0.0.1:7890", "NO_PROXY": "localhost,127.0.0.1"},
    )

    cmd = process._build_ttyd_command(session_exists=False)
    data = process.to_dict()
    schema = process.to_schema()

    wrapper_path = _wrapper_path(cmd[-1])
    wrapper_mode = stat.S_IMODE(os.stat(wrapper_path).st_mode)
    wrapper = _wrapper_script(cmd[-1])

    assert "HTTP_PROXY=http://127.0.0.1:7890" not in cmd[-1]
    assert "NO_PROXY=localhost,127.0.0.1" not in cmd[-1]
    assert wrapper_mode == 0o600
    assert "export HTTP_PROXY=http://127.0.0.1:7890" in wrapper
    assert "export NO_PROXY=localhost,127.0.0.1" in wrapper
    assert data["env"] == {
        "HTTP_PROXY": "http://127.0.0.1:7890",
        "NO_PROXY": "localhost,127.0.0.1",
        "http_proxy": "http://127.0.0.1:7890",
        "no_proxy": "localhost,127.0.0.1",
    }
    assert schema.env == {
        "HTTP_PROXY": "http://127.0.0.1:7890",
        "NO_PROXY": "localhost,127.0.0.1",
        "http_proxy": "http://127.0.0.1:7890",
        "no_proxy": "localhost,127.0.0.1",
    }


def test_local_env_wrapper_command_executes_without_executable_bit() -> None:
    process = TTYDProcess(
        tab_id="tab-env-exec",
        port=12355,
        name="Env Exec Tab",
        agent_type=AgentType.TERMINAL,
        env={"CLAUDE_HUB_TEST_VALUE": "wrapper ok"},
    )

    command = process._with_env(
        'printf \'%s\' "$CLAUDE_HUB_TEST_VALUE"; test -n "$CLAUDE_HUB_TEST_VALUE"'
    )
    wrapper_path = _wrapper_path(command)
    wrapper_mode = stat.S_IMODE(os.stat(wrapper_path).st_mode)
    result = subprocess.run(
        shlex.split(command),
        check=True,
        capture_output=True,
        text=True,
    )

    assert command.startswith("/bin/sh ")
    assert wrapper_mode == 0o600
    assert result.stdout == "wrapper ok"


def test_custom_env_rejects_invalid_names() -> None:
    with pytest.raises(ValueError, match="Invalid environment variable name"):
        TTYDProcess(
            tab_id="tab-invalid-env",
            port=12348,
            name="Invalid Env Tab",
            agent_type=AgentType.TERMINAL,
            env={"BAD-NAME": "value"},
        )


def test_claude_env_model_is_passed_as_startup_model_flag() -> None:
    process = TTYDProcess(
        tab_id="tab-claude-model-env",
        port=12349,
        name="Claude Model Env",
        agent_type=AgentType.CLAUDE,
        env={"ANTHROPIC_MODEL": "claude-opus-4-8"},
    )

    cmd = process._build_ttyd_command(session_exists=False)

    wrapper = _wrapper_script(cmd[-1])

    assert "ANTHROPIC_MODEL=claude-opus-4-8" not in cmd[-1]
    assert "--model claude-opus-4-8" in cmd[-1]
    assert "--settings " in cmd[-1]
    assert "export ANTHROPIC_MODEL=claude-opus-4-8" in wrapper


@pytest.fixture(autouse=True)
def _configured_coding_plan(monkeypatch: MonkeyPatch) -> None:
    from claude_hub.services.ttyd_manager import _VOLCENGINE_CODING_PLAN_MODEL_ALIASES

    for key in (
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "CLAUDE_CODE_SUBAGENT_MODEL",
    ):
        monkeypatch.setitem(DEFAULT_CLAUDE_LAUNCH_ENV, key, "example-code-model")
    for key in (
        "ark/seed-code-0602",
        "ark/seed-code-0602[1m]",
        "ark/seed-code-6062",
        "ark/seed-code-6062[1m]",
    ):
        monkeypatch.setitem(_VOLCENGINE_CODING_PLAN_MODEL_ALIASES, key, "example-code-model")


def test_claude_launch_defaults_to_volcengine_model_env() -> None:
    process = TTYDProcess(
        tab_id="tab-claude-default-model-env",
        port=12356,
        name="Claude Default Model Env",
        agent_type=AgentType.CLAUDE,
    )

    cmd = process._build_ttyd_command(session_exists=False)
    wrapper = _wrapper_script(cmd[-1])
    settings_path = _claude_settings_path(cmd[-1])
    settings_mode = stat.S_IMODE(os.stat(settings_path).st_mode)
    settings = json.load(open(settings_path, encoding="utf-8"))

    for key, value in DEFAULT_CLAUDE_LAUNCH_ENV.items():
        assert process.env[key] == value
        assert f"export {key}={shlex.quote(value)}" in wrapper
        assert settings["env"][key] == value
    assert "--model example-code-model" in cmd[-1]
    assert settings_mode == 0o600
    assert "deepseek" not in json.dumps(settings)


def test_claude_explicit_env_overrides_default_model_env() -> None:
    process = TTYDProcess(
        tab_id="tab-claude-override-model-env",
        port=12357,
        name="Claude Override Model Env",
        agent_type=AgentType.CLAUDE,
        env={"ANTHROPIC_MODEL": "claude-opus-4-8"},
    )

    cmd = process._build_ttyd_command(session_exists=False)
    settings = json.load(open(_claude_settings_path(cmd[-1]), encoding="utf-8"))

    assert "ANTHROPIC_BASE_URL" not in process.env
    assert process.env["ANTHROPIC_MODEL"] == "claude-opus-4-8"
    assert settings["env"]["ANTHROPIC_MODEL"] == "claude-opus-4-8"
    # The tab-id overlay rides along in the settings env so the agent can
    # self-identify; it is kept out of the persisted ``process.env``.
    assert settings["env"]["CLAUDE_HUB_TAB_ID"] == "tab-claude-override-model-env"
    assert "--model claude-opus-4-8" in cmd[-1]


def test_claude_solo_env_model_is_passed_as_startup_model_flag(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHELL", "/bin/zsh")
    process = TTYDProcess(
        tab_id="tab-claude-solo-model-env",
        port=12350,
        name="Claude Solo Model Env",
        solo_mode=True,
        agent_type=AgentType.CLAUDE,
        env={"ANTHROPIC_MODEL": "gateway/model with space"},
    )

    cmd = process._build_ttyd_command(session_exists=False)

    assert cmd[-3:-1] == ["/bin/zsh", "-c"]
    assert "tab-claude-solo-model-env.sh" in cmd[-1]
    assert "IS_SANDBOX=1 claude --dangerously-skip-permissions" in cmd[-1]
    assert "--model " in cmd[-1]
    wrapper = _wrapper_script(cmd[-1])

    assert "ANTHROPIC_MODEL='gateway/model with space'" not in cmd[-1]
    assert "ANTHROPIC_CUSTOM_MODEL_OPTION='gateway/model with space'" not in cmd[-1]
    assert "export ANTHROPIC_MODEL='gateway/model with space'" in wrapper
    assert "ANTHROPIC_CUSTOM_MODEL_OPTION" not in wrapper
    assert "ANTHROPIC_CUSTOM_MODEL_OPTION" not in process.env


def test_structured_claude_solo_uses_native_transport_not_tmux_cli() -> None:
    """For structured (CHAT) Claude solo sessions, the tmux pane hosts an
    inert user shell — the native ProviderSession owns the Claude process and
    applies ``--dangerously-skip-permissions`` directly. The tmux command
    must NOT embed ``--settings`` or launch the provider CLI."""
    process = TTYDProcess(
        tab_id="tab-structured-claude-solo",
        port=12358,
        name="Structured Claude Solo",
        solo_mode=True,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        shell="claude",
        env={"ANTHROPIC_MODEL": "gateway/model"},
    )

    cmd = process._build_ttyd_command(session_exists=False)
    # The last token is the actual shell launched inside the env wrapper.
    launched_shell = shlex.split(cmd[-1])[-1]

    # CHAT sessions run an inert user shell in tmux; the native transport
    # owns the provider CLI and its solo-mode flags.
    assert launched_shell not in ("claude", "codex", "agent")
    assert "--settings" not in cmd[-1]
    assert "bypassPermissionsModeAccepted" not in cmd[-1]


def test_terminal_claude_solo_keeps_interactive_bypass_disclaimer() -> None:
    process = TTYDProcess(
        tab_id="tab-terminal-claude-solo",
        port=12359,
        name="Terminal Claude Solo",
        solo_mode=True,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.TERMINAL,
        env={"ANTHROPIC_MODEL": "gateway/model"},
    )

    cmd = process._build_ttyd_command(session_exists=False)
    settings = json.load(open(_claude_settings_path(cmd[-1]), encoding="utf-8"))

    assert "bypassPermissionsModeAccepted" not in settings
    assert cmd[-1].count("--settings") == 1


def test_claude_custom_model_env_option_is_not_overwritten() -> None:
    process = TTYDProcess(
        tab_id="tab-claude-explicit-custom-model",
        port=12351,
        name="Claude Explicit Custom Model",
        agent_type=AgentType.CLAUDE,
        env={
            "ANTHROPIC_MODEL": "ark/seed-code-0602[1m]",
            "ANTHROPIC_CUSTOM_MODEL_OPTION": "ark/seed-code-0602",
        },
    )

    cmd = process._build_ttyd_command(session_exists=False)

    assert process.env["ANTHROPIC_CUSTOM_MODEL_OPTION"] == "ark/seed-code-0602"
    assert "--model " in cmd[-1]
    assert "export ANTHROPIC_MODEL='ark/seed-code-0602[1m]'" in _wrapper_script(cmd[-1])


def test_claude_volcengine_coding_plan_model_alias_is_normalized() -> None:
    process = TTYDProcess(
        tab_id="tab-claude-volcengine-model",
        port=12352,
        name="Claude Volcengine Model",
        agent_type=AgentType.CLAUDE,
        env={
            "ANTHROPIC_BASE_URL": "https://ark.cn-beijing.volces.com/api/coding",
            "ANTHROPIC_AUTH_TOKEN": "token",
            "ANTHROPIC_MODEL": "ark/seed-code-0602",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "ark/seed-code-0602",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "ark/seed-code-0602",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "ark/seed-code-0602",
            "CLAUDE_CODE_SUBAGENT_MODEL": "ark/seed-code-0602",
        },
    )

    cmd = process._build_ttyd_command(session_exists=False)

    assert process.env["ANTHROPIC_MODEL"] == "example-code-model"
    assert process.env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "example-code-model"
    assert process.env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "example-code-model"
    assert process.env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "example-code-model"
    assert process.env["CLAUDE_CODE_SUBAGENT_MODEL"] == "example-code-model"
    assert "--model example-code-model" in cmd[-1]


def test_claude_volcengine_coding_plan_template_typo_alias_is_normalized() -> None:
    process = TTYDProcess(
        tab_id="tab-claude-volcengine-template-typo-model",
        port=12353,
        name="Claude Volcengine Template Typo Model",
        agent_type=AgentType.CLAUDE,
        env={
            "ANTHROPIC_BASE_URL": "https://ark.cn-beijing.volces.com/api/coding",
            "ANTHROPIC_MODEL": "ark/seed-code-6062",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "ark/seed-code-6062",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "ark/seed-code-6062",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "ark/seed-code-6062",
            "CLAUDE_CODE_SUBAGENT_MODEL": "ark/seed-code-6062",
        },
    )

    cmd = process._build_ttyd_command(session_exists=False)

    assert process.env["ANTHROPIC_MODEL"] == "example-code-model"
    assert process.env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "example-code-model"
    assert process.env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "example-code-model"
    assert process.env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "example-code-model"
    assert process.env["CLAUDE_CODE_SUBAGENT_MODEL"] == "example-code-model"
    assert "ark/seed-code-6062" not in cmd[-1]
    assert "--model example-code-model" in cmd[-1]


def test_claude_super_relay_launch_env_is_preserved_with_proxy() -> None:
    process = TTYDProcess(
        tab_id="tab-claude-super-relay",
        port=12354,
        name="Claude Super Relay",
        agent_type=AgentType.CLAUDE,
        env={
            "ANTHROPIC_BASE_URL": "https://internal.example.invalid",
            "ANTHROPIC_AUTH_TOKEN": "token",
            "ANTHROPIC_MODEL": "ark/seed-code-0602",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "ark/seed-code-0602",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "ark/seed-code-0602",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "ark/seed-code-0602",
            "CLAUDE_CODE_SUBAGENT_MODEL": "ark/seed-code-0602",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "140000",
            "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
            "HTTP_PROXY": "http://127.0.0.1:23456",
            "HTTPS_PROXY": "http://127.0.0.1:23456",
        },
    )

    cmd = process._build_ttyd_command(session_exists=False)
    wrapper = _wrapper_script(cmd[-1])
    settings = json.load(open(_claude_settings_path(cmd[-1]), encoding="utf-8"))

    assert process.env["ANTHROPIC_BASE_URL"] == "https://internal.example.invalid"
    assert process.env["ANTHROPIC_MODEL"] == "ark/seed-code-0602"
    assert process.env["HTTP_PROXY"] == "http://127.0.0.1:23456"
    assert process.env["HTTPS_PROXY"] == "http://127.0.0.1:23456"
    assert "ANTHROPIC_CUSTOM_MODEL_OPTION" not in process.env
    assert "NODE_TLS_REJECT_UNAUTHORIZED" not in process.env
    assert "https://127.0.0.1:" not in json.dumps(settings)
    assert "export ANTHROPIC_BASE_URL=https://internal.example.invalid" in wrapper
    assert "export ANTHROPIC_MODEL=ark/seed-code-0602" in wrapper
    assert "export HTTP_PROXY=http://127.0.0.1:23456" in wrapper
    assert "export HTTPS_PROXY=http://127.0.0.1:23456" in wrapper
    assert settings["env"]["ANTHROPIC_BASE_URL"] == "https://internal.example.invalid"
    assert settings["env"]["ANTHROPIC_MODEL"] == "ark/seed-code-0602"
    assert "--model ark/seed-code-0602" in cmd[-1]


def test_workspace_metadata_is_serialized_to_tab_schema_and_state() -> None:
    process = TTYDProcess(
        tab_id="tab-workspace-agent",
        port=12348,
        name="Workspace Agent",
        cwd="/tmp/project",
        solo_mode=True,
        agent_type=AgentType.CODEX,
        workspace_id="workspace-1",
        workspace_name="Workspace One",
        workspace_role=WorkspaceSessionRole.ORCHESTRATOR,
    )

    data = process.to_dict()
    schema = process.to_schema()

    assert data["workspace_id"] == "workspace-1"
    assert data["workspace_name"] == "Workspace One"
    assert data["workspace_role"] == "orchestrator"
    assert schema.workspace_id == "workspace-1"
    assert schema.workspace_name == "Workspace One"
    assert schema.workspace_role == WorkspaceSessionRole.ORCHESTRATOR


def test_remote_codex_solo_mode_uses_reconnect_launcher(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setattr(
        ttyd_manager_module.remote_profile_manager,
        "get_profile",
        lambda profile_id: RemoteProfile(
            id=profile_id,
            name="DevBox",
            ssh_host="devbox",
            default_cwd="~/workspace",
        ),
    )
    process = TTYDProcess(
        tab_id="tab-remote-codex",
        port=12348,
        name="Remote Codex",
        solo_mode=True,
        agent_type=AgentType.CODEX,
        target=ExecutionTarget.REMOTE,
        remote_profile_id="devbox",
        remote_cwd="~/repo",
        remote_reconnect=True,
    )

    cmd = process._build_ttyd_command(session_exists=False)

    assert cmd[-3] == "/bin/zsh"
    assert cmd[-2] == "-lc"
    launcher = cmd[-1]
    assert "while true; do" in launcher
    assert "ssh -tt -o LogLevel=ERROR -- devbox" in launcher
    assert "$HOME/.nvm/versions/node" in launcher
    assert "cd ~/repo" in launcher
    assert "Remote cwd not found: %s; using home directory" in launcher
    assert "cd ~ ||" in launcher
    assert "tmux new-session -d -s claude-hub-tab-remo" in launcher
    assert "tmux set-option -t claude-hub-tab-remo status off" in launcher
    assert "tmux set-option -t claude-hub-tab-remo mouse off" in launcher
    assert "tmux set-option -t claude-hub-tab-remo focus-events on" in launcher
    assert "tmux set-window-option -t claude-hub-tab-remo mode-keys vi" in launcher
    assert "exec tmux attach-session -t claude-hub-tab-remo" in launcher
    assert "Remote tmux not found in PATH; starting without remote tmux persistence" in launcher
    assert "codex --ask-for-approval never --sandbox danger-full-access" in launcher


def test_chat_remote_ttyd_command_does_not_ssh(monkeypatch: MonkeyPatch) -> None:
    """Chat launch is native/local; remote SSH is a later elif and must not run."""
    monkeypatch.setattr(
        ttyd_manager_module.remote_profile_manager,
        "get_profile",
        lambda profile_id: RemoteProfile(
            id=profile_id,
            name="DevBox",
            ssh_host="devbox",
        ),
    )
    process = TTYDProcess(
        tab_id="tab-chat-remote",
        port=12360,
        name="Chat Remote",
        solo_mode=True,
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        target=ExecutionTarget.REMOTE,
        remote_profile_id="devbox",
        remote_cwd="~/repo",
    )
    cmd = process._build_ttyd_command(session_exists=False)
    joined = " ".join(cmd)
    assert "ssh" not in joined
    assert process.shell in joined or os.environ.get("SHELL", "/bin/bash") in joined


def test_remote_launcher_starts_agent_after_missing_cwd_fallback(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ttyd_manager_module.remote_profile_manager,
        "get_profile",
        lambda profile_id: RemoteProfile(
            id=profile_id,
            name="DevBox",
            ssh_host="devbox",
        ),
    )
    process = TTYDProcess(
        tab_id="tab-remote-claude",
        port=12356,
        name="Remote Claude",
        solo_mode=True,
        agent_type=AgentType.CLAUDE,
        target=ExecutionTarget.REMOTE,
        remote_profile_id="devbox",
        remote_cwd="/Users/local/project",
    )

    launcher = process._build_ttyd_command(session_exists=False)[-1]

    assert "cd /Users/local/project ||" in launcher
    assert "Remote cwd not found: %s; using home directory" in launcher
    assert "cd ~ ||" in launcher
    assert launcher.index("cd /Users/local/project ||") < launcher.index(
        "tmux new-session -d -s claude-hub-tab-remo"
    )
    assert "IS_SANDBOX=1 claude --dangerously-skip-permissions" in launcher
    assert "--settings" not in launcher


def test_remote_terminal_can_disable_reconnect(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        ttyd_manager_module.remote_profile_manager,
        "get_profile",
        lambda profile_id: RemoteProfile(
            id=profile_id,
            name="DevBox",
            ssh_host="devbox",
            user="tiger",
            port=2222,
        ),
    )
    process = TTYDProcess(
        tab_id="tab-remote-terminal",
        port=12349,
        name="Remote Terminal",
        agent_type=AgentType.TERMINAL,
        target=ExecutionTarget.REMOTE,
        remote_profile_id="devbox",
        remote_cwd="/opt/tiger/app",
        remote_reconnect=False,
    )

    launcher = process._build_ttyd_command(session_exists=False)[-1]

    assert launcher.startswith("exec ")
    assert "ssh -tt -o LogLevel=ERROR -p 2222 -- tiger@devbox" in launcher
    assert "cd /opt/tiger/app" in launcher
    assert "${SHELL:-/bin/bash} -l" in launcher


def test_remote_workspace_forwarding_adds_reverse_ssh_port(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        ttyd_manager_module.remote_profile_manager,
        "get_profile",
        lambda profile_id: RemoteProfile(
            id=profile_id,
            name="DevBox",
            ssh_host="devbox",
            user="tiger",
        ),
    )
    process = TTYDProcess(
        tab_id="tab-remote-forward",
        port=12351,
        name="Remote Forward",
        agent_type=AgentType.CODEX,
        target=ExecutionTarget.REMOTE,
        remote_profile_id="devbox",
        remote_forward_port=18173,
    )

    launcher = process._build_ttyd_command(session_exists=False)[-1]

    assert "-o ExitOnForwardFailure=yes" in launcher
    assert f"-R 127.0.0.1:18173:127.0.0.1:{ttyd_manager_module.settings.port}" in launcher
    assert "ssh -tt -o LogLevel=ERROR" in launcher
    assert "tiger@devbox" in launcher


def test_remote_capture_ssh_command_is_noninteractive(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        ttyd_manager_module.remote_profile_manager,
        "get_profile",
        lambda profile_id: RemoteProfile(
            id=profile_id,
            name="DevBox",
            ssh_host="devbox",
            user="tiger",
            port=2222,
        ),
    )
    process = TTYDProcess(
        tab_id="tab-remote-capture",
        port=12352,
        name="Remote Capture",
        target=ExecutionTarget.REMOTE,
        remote_profile_id="devbox",
    )

    cmd = process._build_remote_ssh_command("tmux capture-pane")

    assert cmd == [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "NumberOfPasswordPrompts=0",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "LogLevel=ERROR",
        "-p",
        "2222",
        "--",
        "tiger@devbox",
        "tmux capture-pane",
    ]


@pytest.mark.asyncio
async def test_remote_history_prefers_remote_tmux_capture(monkeypatch: MonkeyPatch) -> None:
    process = TTYDProcess(
        tab_id="tab-remote-history",
        port=12353,
        name="Remote History",
        target=ExecutionTarget.REMOTE,
        remote_profile_id="devbox",
    )
    commands: list[str] = []

    async def fake_remote(remote_command: str) -> str:
        commands.append(remote_command)
        return "remote scrollback\nremote visible\n"

    async def fail_local(_lines: int = 100000) -> str:
        raise AssertionError("local history should not be used when remote capture succeeds")

    monkeypatch.setattr(process, "_run_remote_capture_command", fake_remote)
    monkeypatch.setattr(process, "_capture_local_history", fail_local)

    history = await process.capture_history(lines=500, prefer_remote=True)

    assert history == "remote scrollback\nremote visible\n"
    assert len(commands) == 1
    assert "tmux capture-pane -p -e -S -500 -t claude-hub-tab-remo" in commands[0]


@pytest.mark.asyncio
async def test_remote_history_falls_back_to_local_tmux_on_capture_failure(
    monkeypatch: MonkeyPatch,
) -> None:
    process = TTYDProcess(
        tab_id="tab-remote-fallback",
        port=12354,
        name="Remote Fallback",
        target=ExecutionTarget.REMOTE,
        remote_profile_id="devbox",
    )

    async def fail_remote(_lines: int = 100000) -> str:
        raise RuntimeError("ssh unavailable")

    async def fake_local(_lines: int = 100000) -> str:
        return "local visible\n"

    monkeypatch.setattr(process, "_capture_remote_history", fail_remote)
    monkeypatch.setattr(process, "_capture_local_history", fake_local)

    assert await process.capture_history(lines=500, prefer_remote=True) == "local visible\n"


@pytest.mark.asyncio
async def test_get_tab_history_requests_remote_preferred_capture(monkeypatch: MonkeyPatch) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    process = TTYDProcess(
        tab_id="tab-1",
        port=12355,
        name="History Tab",
    )
    calls: list[tuple[int, bool]] = []

    async def fake_capture_history(lines: int, prefer_remote: bool = False) -> str:
        calls.append((lines, prefer_remote))
        return "history"

    monkeypatch.setattr(process, "capture_history", fake_capture_history)
    manager.processes = {process.tab_id: process}

    assert await manager.get_tab_history("tab-1", lines=250) == "history"
    assert calls == [(250, True)]


@pytest.mark.asyncio
async def test_chat_status_uses_native_turn_in_flight_not_inert_tmux(
    monkeypatch: MonkeyPatch,
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    manager._status_cache = {}
    process = TTYDProcess(
        tab_id="chat-working",
        port=12349,
        name="Native Chat",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    manager.processes = {process.tab_id: process}

    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(
            status=AgentRuntimeStatus.WORKING,
            detail="native provider turn is in flight",
        ),
        raising=False,
    )

    async def fail_capture(*_args, **_kwargs) -> str:
        raise AssertionError("Chat status must not inspect the inert tmux shell")

    monkeypatch.setattr(process, "capture_history", fail_capture)
    status = await manager.get_tab_agent_status(
        process.tab_id,
        use_cache=False,
        live_sessions={process.tmux_session},
    )

    assert status is not None
    assert status.status == AgentRuntimeStatus.WORKING
    assert status.detail == "native provider turn is in flight"


@pytest.mark.asyncio
async def test_list_statuses_excludes_archived_tabs_by_default(
    monkeypatch: MonkeyPatch,
) -> None:
    """The default status snapshot mirrors ``GET /api/tabs``: archived tabs
    are hidden. Otherwise the sidebar's 5-second status poll sees them as
    "unknown new tabs" and triggers a full tab-list refresh forever.
    Callers that pass an explicit ``tab_ids`` (e.g. the workspace monitor)
    keep full control of what gets sampled.
    """

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    manager._status_cache = {}
    active = TTYDProcess(
        tab_id="chat-active",
        port=12361,
        name="Active Chat",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    archived = TTYDProcess(
        tab_id="chat-archived",
        port=12362,
        name="Archived Chat",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    archived.archived = True
    manager.processes = {active.tab_id: active, archived.tab_id: archived}
    manager._tab_order = [active.tab_id, archived.tab_id]

    async def fake_list_sessions() -> set[str]:
        return set()

    monkeypatch.setattr(ttyd_manager_module, "_tmux_list_sessions", fake_list_sessions)
    monkeypatch.setattr(
        ttyd_manager_module,
        "get_tab_native_runtime_snapshot",
        lambda _tab_id: SimpleNamespace(
            status=AgentRuntimeStatus.IDLE,
            detail="native provider is ready",
        ),
        raising=False,
    )

    statuses = await manager.list_tab_agent_statuses()
    assert [status.tab_id for status in statuses] == [active.tab_id]

    explicit = await manager.list_tab_agent_statuses(tab_ids=[active.tab_id, archived.tab_id])
    assert {status.tab_id for status in explicit} == {active.tab_id, archived.tab_id}


def test_claude_spinner_status_classifies_as_working(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    process = TTYDProcess(
        tab_id="tab-claude-spinner",
        port=12350,
        name="Claude Spinner",
        agent_type=AgentType.CLAUDE,
    )

    status, status_text, detail, _last_changed_at = manager._classify_agent_status(
        process,
        "\n".join(
            [
                '⏺ Bash(ssh merlin_dev_ff45d_16 "grep -rn forward ...")',
                "  ⎿  ... +44 lines (ctrl+o to expand)",
                "✢ Gusting… (52s · ↑ 1.5k tokens · thought for 2s)",
                "  ⎿  Tip: Use /btw to ask a quick side question",
                "     without interrupting Claude's current work",
                "────────────────────────────────────────────────────",
                "❯ ",
                "────────────────────────────────────────────────────",
                "  ⏵⏵ bypass permissions on (shift+tab to cycle) ·",
            ]
        ),
        "hash",
        "zsh",
    )

    assert status == AgentRuntimeStatus.WORKING
    assert status_text == "Working"
    assert detail == "agent is processing"


def test_codex_running_tool_status_classifies_as_working(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    process = TTYDProcess(
        tab_id="tab-codex-running",
        port=12351,
        name="Codex Running",
        agent_type=AgentType.CODEX,
    )

    status, status_text, detail, _last_changed_at = manager._classify_agent_status(
        process,
        "\n".join(
            [
                '⏺ Bash(ssh merlin_dev "pytest tests")',
                "  ⎿  Running… (5s)",
                "     (ctrl+b ctrl+b (twice) to run in background)",
                "────────────────────────────────────────────────────",
                "❯ ",
                "────────────────────────────────────────────────────",
                "  ⏵⏵ bypass permissions on (shift+tab to cycle) ·",
            ]
        ),
        "hash",
        "zsh",
    )

    assert status == AgentRuntimeStatus.WORKING
    assert status_text == "Working"
    assert detail == "agent is processing"


def test_cursor_running_tokens_status_classifies_as_working(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    process = TTYDProcess(
        tab_id="tab-cursor-running",
        port=12354,
        name="Cursor Running",
        agent_type=AgentType.CURSOR,
    )

    status, status_text, detail, _last_changed_at = manager._classify_agent_status(
        process,
        "\n".join(
            [
                "  Read ...c634c238-083f-42d5-8dce-ec6929738d79/snapshot.md",
                "  $ curl -sS -X POST http://localhost:8173/api/workspaces/...",
                "  $ ssh merlin_dev_ff45d_16 'ls /opt/tiger/xperf_gpt_triton'",
                "",
                "  Running 662 tokens",
                "› Add a follow-up",
                "ctrl+c to stop",
                "Opus 4.7 1M High Thinking · MAX · 4.2%   Auto-run",
            ]
        ),
        "hash-cursor",
        "agent",
    )

    assert status == AgentRuntimeStatus.WORKING
    assert status_text == "Working"
    assert detail == "agent is processing"


_FROZEN_WORKING_FRAME = "\n".join(
    [
        "⏺ Now let me also add CSS for the attachment empty hint.",
        "✻ Implementing frontend task edit modal enhancements… (14m 59s · ↑ 16.9k tokens)",
        "  ⎿  ✔ Implement backend schema and update_task changes",
        "     ◼ Implement frontend task edit/create modal enhancements",
        "     ◻ Validate changes and update changelog",
        "────────────────────────────────────────────────────",
        "❯ ",
        "────────────────────────────────────────────────────",
        "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt · ctrl+t to hide tasks",
    ]
)


def test_frozen_working_frame_classifies_as_stuck(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    # Simulate a frame first observed well past the staleness window: the agent
    # left a working frame on screen but nothing has changed since.
    first_seen = datetime.now() - timedelta(
        seconds=ttyd_manager_module._WORKING_FRAME_STALE_SECONDS + 30
    )
    manager._status_snapshots = {
        "tab-frozen": {
            "hash": "frozen-hash",
            "last_changed_at": first_seen,
            "frame_first_seen_at": first_seen,
        }
    }
    process = TTYDProcess(
        tab_id="tab-frozen",
        port=12360,
        name="Frozen Working",
        agent_type=AgentType.CLAUDE,
    )

    status, status_text, _detail, _last_changed_at = manager._classify_agent_status(
        process,
        _FROZEN_WORKING_FRAME,
        "frozen-hash",
        "zsh",
    )

    assert status == AgentRuntimeStatus.ATTENTION
    assert status_text == "Agent may be stuck"


def test_ticking_working_frame_stays_working(monkeypatch: MonkeyPatch) -> None:
    """A live spinner repaints each sample, so a changed frame stays WORKING."""

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    # Previous sample had a different hash and is old; the new (changed) frame
    # resets frame_first_seen_at, so it must not be treated as stale.
    old = datetime.now() - timedelta(seconds=ttyd_manager_module._WORKING_FRAME_STALE_SECONDS + 120)
    manager._status_snapshots = {
        "tab-ticking": {
            "hash": "previous-hash",
            "last_changed_at": old,
            "frame_first_seen_at": old,
        }
    }
    process = TTYDProcess(
        tab_id="tab-ticking",
        port=12361,
        name="Ticking Working",
        agent_type=AgentType.CLAUDE,
    )

    status, status_text, detail, _last_changed_at = manager._classify_agent_status(
        process,
        _FROZEN_WORKING_FRAME,  # same content, but a NEW hash this sample
        "new-hash",
        "zsh",
    )

    assert status == AgentRuntimeStatus.WORKING
    assert status_text == "Working"
    assert detail == "agent is processing"


def test_frozen_working_frame_with_task_panel_classifies_as_stuck(
    monkeypatch: MonkeyPatch,
) -> None:
    """Persistent bottom task panel must not keep a stopped agent 'working'."""

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    first_seen = datetime.now() - timedelta(
        seconds=ttyd_manager_module._WORKING_FRAME_STALE_SECONDS + 5
    )
    manager._status_snapshots = {
        "tab-panel": {
            "hash": "panel-hash",
            "last_changed_at": first_seen,
            "frame_first_seen_at": first_seen,
        }
    }
    process = TTYDProcess(
        tab_id="tab-panel",
        port=12362,
        name="Frozen Panel",
        agent_type=AgentType.CLAUDE,
    )

    output = "\n".join(
        [
            "✻ Implementing frontend task edit modal enhancements… (8m 2s · ↑ 9k tokens)",
            "  3 tasks (0 done, 1 in progress, 2 open)",
            "  ◼ Implement frontend task edit/create modal enhancements",
            "  ◻ Validate changes and update changelog",
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt · ctrl+t to hide tasks",
        ]
    )

    status, status_text, _detail, _last_changed_at = manager._classify_agent_status(
        process,
        output,
        "panel-hash",
        "zsh",
    )

    assert status == AgentRuntimeStatus.ATTENTION
    assert status_text == "Agent may be stuck"


def test_codex_selection_prompt_classifies_as_attention(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    process = TTYDProcess(
        tab_id="tab-codex-selection",
        port=12352,
        name="Codex Selection",
        agent_type=AgentType.CODEX,
    )

    status, status_text, detail, _last_changed_at = manager._classify_agent_status(
        process,
        "\n".join(
            [
                "待你决定:",
                "- 这是 feature branch, 要不要我 git push?",
                "› please continue",
                "Push 合并 commit a8f4909e 到 origin/feat/vidpool_adapter?",
                "❯ 1. Push",
                "2. 不 push, 留本地",
                "3. Type something.",
                "4. Chat about this",
                "",
                "Enter to select · Tab/Arrow keys to navigate · Esc to cancel",
            ]
        ),
        "hash",
        "codex",
    )

    assert status == AgentRuntimeStatus.ATTENTION
    assert status_text == "Agent waiting for input"
    assert detail == "needs your response"


# Codex (GPT-5.5) renders its working indicator ABOVE a tall persistent bottom
# chrome: the ›/❯ composer, a "Queued follow-up inputs" panel that grows one
# line per queued item, and a model footer. That chrome exceeds the bottom-10
# window the generic scan inspects, so these frames exercise the codex-specific
# wider scan. Frame text is modeled on real captures in backend.log.
_CODEX_BRAILLE_WORKING_FRAME = "\n".join(
    [
        "  → gc.collect() 和 call_malloc_trim() 耗时怎么样？",
        "",
        " ⠀⠞ Working  4.03k tokens",
        "",
        "",
        "› Add a follow-up",
        "",
        "  Queued follow-up inputs (3):",
        "    1. 继续",
        "    2. 继续",
        "    3. 继续",
        "",
        "  GPT-5.5 272K Extra High · MAX · 30.7% · 16 files edited      Auto-run",
        "  ~/Projects/codex_workspace · main",
    ]
)

_CODEX_BULLET_WORKING_FRAME = "\n".join(
    [
        "  The task is back in working state. Report progress with the same task_id.",
        "",
        "• Working (3s • esc to interrupt)",
        "",
        "",
        "› Find and fix a bug in @filename",
        "",
        "  Queued follow-up inputs (10):",
        "    1. 继续",
        "    2. 继续",
        "    3. 继续",
        "    4. 继续",
        "    5. 继续",
        "    6. 继续",
        "    7. 继续",
        "    8. 继续",
        "    9. 继续",
        "    10. 继续",
        "",
        "  gpt-5.5 medium · ~/claude_hub",
    ]
)

_CODEX_IDLE_FRAME = "\n".join(
    [
        "  → previous answer text from the agent is shown here",
        "",
        "› ",
        "",
        "  gpt-5.5 medium · ~/claude_hub",
        "  ? for shortcuts",
    ]
)


def test_codex_braille_working_above_chrome_classifies_as_working(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    process = TTYDProcess(
        tab_id="tab-codex-braille",
        port=12362,
        name="Codex Braille",
        agent_type=AgentType.CODEX,
    )

    status, status_text, detail, _last_changed_at = manager._classify_agent_status(
        process,
        _CODEX_BRAILLE_WORKING_FRAME,
        "hash-codex-braille",
        "codex",
    )

    assert status == AgentRuntimeStatus.WORKING
    assert status_text == "Working"
    assert detail == "agent is processing"


def test_codex_bullet_working_above_chrome_classifies_as_working(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    process = TTYDProcess(
        tab_id="tab-codex-bullet",
        port=12363,
        name="Codex Bullet",
        agent_type=AgentType.CODEX,
    )

    status, status_text, detail, _last_changed_at = manager._classify_agent_status(
        process,
        _CODEX_BULLET_WORKING_FRAME,
        "hash-codex-bullet",
        "codex",
    )

    assert status == AgentRuntimeStatus.WORKING
    assert status_text == "Working"
    assert detail == "agent is processing"


def test_codex_idle_frame_classifies_as_idle(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    process = TTYDProcess(
        tab_id="tab-codex-idle",
        port=12364,
        name="Codex Idle",
        agent_type=AgentType.CODEX,
    )

    status, status_text, _detail, _last_changed_at = manager._classify_agent_status(
        process,
        _CODEX_IDLE_FRAME,
        "hash-codex-idle",
        "codex",
    )

    assert status == AgentRuntimeStatus.IDLE
    assert status_text == "Idle"


def test_codex_working_marker_ignored_for_non_codex_agent(
    monkeypatch: MonkeyPatch,
) -> None:
    # The codex wider-scan path is keyed on agent_type. A Claude session showing
    # an above-chrome codex-style line must not be classified WORKING by it —
    # only the agent's own markers (absent here) drive its status.
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    process = TTYDProcess(
        tab_id="tab-claude-not-codex",
        port=12365,
        name="Claude Not Codex",
        agent_type=AgentType.CLAUDE,
    )

    status, _status_text, _detail, _last_changed_at = manager._classify_agent_status(
        process,
        _CODEX_BRAILLE_WORKING_FRAME,
        "hash-claude-not-codex",
        "claude",
    )

    assert status != AgentRuntimeStatus.WORKING


def test_codex_frozen_working_frame_classifies_as_stuck(monkeypatch: MonkeyPatch) -> None:
    # A busy codex frame that has not repainted past the staleness window is a
    # stopped agent behind a lingering "working" frame — flag ATTENTION, not
    # working-forever. Confirms the codex path routes through working_or_stale().
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    first_seen = datetime.now() - timedelta(
        seconds=ttyd_manager_module._WORKING_FRAME_STALE_SECONDS + 30
    )
    manager._status_snapshots = {
        "tab-codex-frozen": {
            "hash": "codex-frozen-hash",
            "last_changed_at": first_seen,
            "frame_first_seen_at": first_seen,
        }
    }
    process = TTYDProcess(
        tab_id="tab-codex-frozen",
        port=12366,
        name="Codex Frozen",
        agent_type=AgentType.CODEX,
    )

    status, status_text, _detail, _last_changed_at = manager._classify_agent_status(
        process,
        _CODEX_BRAILLE_WORKING_FRAME,
        "codex-frozen-hash",
        "codex",
    )

    assert status == AgentRuntimeStatus.ATTENTION
    assert status_text == "Agent may be stuck"


def test_shell_prompt_takes_priority_over_working_markers(
    monkeypatch: MonkeyPatch,
) -> None:
    """A bare shell prompt on the last line means the agent has finished and
    returned to a prompt. This must take priority over working markers
    (e.g. "esc to interrupt") lingering in the bottom-10 scrollback, so the
    agent is promptly classified idle instead of stuck in "working"."""

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    process = TTYDProcess(
        tab_id="tab-prompt-priority",
        port=12370,
        name="Prompt Priority",
        agent_type=AgentType.CLAUDE,
    )

    # Frame: the agent has finished; the shell prompt is on the last line, but
    # "esc to interrupt" (a working marker) is still visible a few lines up.
    output = "\n".join(
        [
            "✻ Implementing frontend task edit modal enhancements… (8m 2s · ↑ 9k tokens)",
            "  ⎿  ✔ Implement backend schema and update_task changes",
            "     ◼ Implement frontend task edit/create modal enhancements",
            "────────────────────────────────────────────────────",
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt · ctrl+t to hide tasks",
            "❯ ",
        ]
    )

    status, status_text, detail, _last_changed_at = manager._classify_agent_status(
        process,
        output,
        "prompt-priority-hash",
        "zsh",
    )

    assert status == AgentRuntimeStatus.IDLE
    assert status_text == "Idle"
    assert detail == "shell prompt visible"


def test_idle_hints_take_priority_over_working_markers(
    monkeypatch: MonkeyPatch,
) -> None:
    """Claude Code idle hints ("? for shortcuts") on the bottom lines must
    take priority over working markers higher in the scrollback."""

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._status_snapshots = {}
    process = TTYDProcess(
        tab_id="tab-idle-hint-priority",
        port=12371,
        name="Idle Hint Priority",
        agent_type=AgentType.CLAUDE,
    )

    # Frame: idle hints are visible on the bottom lines, but a working marker
    # ("esc to interrupt") is still in the bottom-10 scrollback.
    output = "\n".join(
        [
            "✻ Implementing frontend task edit modal enhancements… (8m 2s · ↑ 9k tokens)",
            "  ⎿  ✔ Implement backend schema and update_task changes",
            "     ◼ Implement frontend task edit/create modal enhancements",
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt · ctrl+t to hide tasks",
            "  ? for shortcuts",
            "  / for commands",
        ]
    )

    status, status_text, detail, _last_changed_at = manager._classify_agent_status(
        process,
        output,
        "idle-hint-priority-hash",
        "zsh",
    )

    assert status == AgentRuntimeStatus.IDLE
    assert status_text == "Idle"
    assert detail == "agent prompt visible"


def test_frozen_working_frame_45s_window_classifies_as_stuck(
    monkeypatch: MonkeyPatch,
) -> None:
    """A working frame that has not changed for longer than the (45s) staleness
    window must be classified as ATTENTION, not linger in WORKING."""

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    first_seen = datetime.now() - timedelta(
        seconds=ttyd_manager_module._WORKING_FRAME_STALE_SECONDS + 5
    )
    manager._status_snapshots = {
        "tab-frozen-45s": {
            "hash": "frozen-45s-hash",
            "last_changed_at": first_seen,
            "frame_first_seen_at": first_seen,
        }
    }
    process = TTYDProcess(
        tab_id="tab-frozen-45s",
        port=12372,
        name="Frozen 45s",
        agent_type=AgentType.CLAUDE,
    )

    status, status_text, _detail, _last_changed_at = manager._classify_agent_status(
        process,
        _FROZEN_WORKING_FRAME,
        "frozen-45s-hash",
        "zsh",
    )

    assert status == AgentRuntimeStatus.ATTENTION
    assert status_text == "Agent may be stuck"


def test_working_frame_within_45s_window_stays_working(
    monkeypatch: MonkeyPatch,
) -> None:
    """A working frame that has not changed but is still within the (45s)
    staleness window must stay WORKING (e.g. a slow tool call that briefly
    stops repainting)."""

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists", lambda _session: True)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    first_seen = datetime.now() - timedelta(
        seconds=ttyd_manager_module._WORKING_FRAME_STALE_SECONDS - 5
    )
    manager._status_snapshots = {
        "tab-within-45s": {
            "hash": "within-45s-hash",
            "last_changed_at": first_seen,
            "frame_first_seen_at": first_seen,
        }
    }
    process = TTYDProcess(
        tab_id="tab-within-45s",
        port=12373,
        name="Within 45s",
        agent_type=AgentType.CLAUDE,
    )

    status, status_text, detail, _last_changed_at = manager._classify_agent_status(
        process,
        _FROZEN_WORKING_FRAME,
        "within-45s-hash",
        "zsh",
    )

    assert status == AgentRuntimeStatus.WORKING
    assert status_text == "Working"
    assert detail == "agent is processing"


@pytest.mark.asyncio
async def test_ensure_tab_running_starts_missing_ttyd_listener(monkeypatch: MonkeyPatch) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._start_locks = {}
    process = TTYDProcess(
        tab_id="tab-missing-ttyd",
        port=12353,
        name="Missing TTYD",
        agent_type=AgentType.CODEX,
    )
    manager.processes = {process.tab_id: process}

    started: list[str] = []

    async def fake_start(self: TTYDProcess) -> None:
        started.append(self.tab_id)
        self.is_active = True

    async def existing_tmux(_session_name: str) -> bool:
        return True

    monkeypatch.setattr(ttyd_manager_module, "_is_local_port_listening", lambda _port: False)
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", existing_tmux)
    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(manager, "_save_state", lambda: None)

    tab = await manager.ensure_tab_running(process.tab_id)

    assert tab is not None
    assert tab.id == process.tab_id
    assert tab.is_active is True
    assert started == [process.tab_id]


@pytest.mark.asyncio
async def test_ensure_tab_running_reuses_existing_listener(monkeypatch: MonkeyPatch) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._start_locks = {}
    process = TTYDProcess(
        tab_id="tab-existing-ttyd",
        port=12354,
        name="Existing TTYD",
        agent_type=AgentType.CODEX,
    )
    manager.processes = {process.tab_id: process}

    async def fail_start(self: TTYDProcess) -> None:
        raise AssertionError("start should not be called when the port already listens")

    monkeypatch.setattr(ttyd_manager_module, "_is_local_port_listening", lambda _port: True)
    monkeypatch.setattr(TTYDProcess, "start", fail_start)

    tab = await manager.ensure_tab_running(process.tab_id)

    assert tab is not None
    assert tab.id == process.tab_id
    assert tab.is_active is True


@pytest.mark.asyncio
async def test_ensure_tab_running_skips_archived_tab(monkeypatch: MonkeyPatch) -> None:
    """Archived tabs must not be silently restarted by terminal access."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._start_locks = {}
    process = TTYDProcess(
        tab_id="tab-archived",
        port=12355,
        name="Archived Tab",
        agent_type=AgentType.CLAUDE,
        archived=True,
    )
    manager.processes = {process.tab_id: process}

    async def fail_start(self: TTYDProcess) -> None:
        raise AssertionError("start must not be called for an archived tab")

    monkeypatch.setattr(TTYDProcess, "start", fail_start)

    tab = await manager.ensure_tab_running(process.tab_id)

    assert tab is None
    assert process.is_active is False


# --- Reboot recovery (resume prior conversation on machine restart) ---------


def test_claude_fresh_launch_pins_stable_session_id() -> None:
    process = TTYDProcess(
        tab_id="tab-claude-fresh-session",
        port=12360,
        name="Claude Fresh",
        agent_type=AgentType.CLAUDE,
    )

    # A fresh claude tab gets a stable id and pins it via --session-id so a
    # later reboot can resume exactly this conversation.
    assert process.agent_session_id
    cmd = process._build_ttyd_command(session_exists=False)
    assert f"--session-id {process.agent_session_id}" in cmd[-1]
    assert "--resume" not in cmd[-1]


def test_codex_tabs_get_placeholder_session_id() -> None:
    # Codex now gets a placeholder uuid at construction time (overwritten by
    # the real codex-assigned id via post-launch discovery). This placeholder
    # lets tabs.json round-trip a value for agent_session_id before discovery
    # completes.
    process = TTYDProcess(
        tab_id="tab-codex-placeholder",
        port=12361,
        name="Codex Placeholder",
        agent_type=AgentType.CODEX,
    )
    assert process.agent_session_id is not None
    # Looks like a uuid.
    import re as _re

    assert _re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        process.agent_session_id,
    )


def test_cursor_pins_session_id_terminal_does_not() -> None:
    # Cursor is a constructive pin — always gets a uuid4 even without an
    # explicit id, so it can --resume <uuid> on recovery (and fall through to
    # fresh if the store doesn't exist yet).
    cursor = TTYDProcess(
        tab_id="tab-cursor-no-explicit",
        port=12361,
        name="No Session",
        agent_type=AgentType.CURSOR,
    )
    assert cursor.agent_session_id is not None
    assert "-" in cursor.agent_session_id and len(cursor.agent_session_id) == 36
    # Plain terminal still has no agent session id.
    terminal = TTYDProcess(
        tab_id="tab-terminal-no-session",
        port=12362,
        name="No Session",
        agent_type=AgentType.TERMINAL,
    )
    assert terminal.agent_session_id is None


def test_cursor_transcript_data_dir_is_pinned_to_child_environment(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A custom child HOME must not split Cursor's writer from its observer."""
    monkeypatch.setattr(
        ttyd_manager_module,
        "cursor_cli_version_from_executable",
        lambda: "2026.08.25-3e8eec8",
    )
    child_home = tmp_path / "isolated-home"
    sid = str(uuid.uuid4())
    data_dir = child_home / ".cursor"
    transcript = ttyd_manager_module.cursor_terminal_transcript_path(
        "/workspace", sid, data_dir=str(data_dir)
    )

    process = TTYDProcess(
        tab_id="tab-cursor-transcript-env",
        port=12363,
        name="Cursor Transcript",
        agent_type=AgentType.CURSOR,
        cwd="/workspace",
        env={"HOME": str(child_home)},
        agent_session_id=sid,
        cursor_transport="terminal_transcript",
        cursor_data_dir=str(data_dir),
        cursor_cli_version="2026.08.25-3e8eec8",
        cursor_transcript_path=str(transcript),
        cursor_transcript_schema="cli-transcript-v1",
    )

    assert process.cursor_transport == "terminal_transcript"
    assert process.cursor_data_dir == str(data_dir)
    assert process.env["CURSOR_DATA_DIR"] == str(data_dir)


def test_should_recover_only_when_persisted_and_session_gone() -> None:
    process = TTYDProcess(
        tab_id="tab-recover-flag",
        port=12362,
        name="Recover Flag",
        agent_type=AgentType.CLAUDE,
        from_persisted_state=True,
    )

    # Reboot: persisted tab whose tmux session is gone -> recover.
    assert process._should_recover(session_exists=False) is True
    # Backend-only restart: tmux session still alive -> reattach, no resume.
    assert process._should_recover(session_exists=True) is False


def test_fresh_tab_never_recovers() -> None:
    # A brand new tab (not from persisted state) must never resume.
    process = TTYDProcess(
        tab_id="tab-fresh-no-recover",
        port=12363,
        name="Fresh No Recover",
        agent_type=AgentType.CLAUDE,
        from_persisted_state=False,
    )
    assert process._should_recover(session_exists=False) is False


def test_fresh_tab_with_explicit_session_id_recovers() -> None:
    # A fresh tab created with an explicit agent_session_id (e.g. the user
    # picked a specific Codex session to resume) must recover so the launch
    # command runs codex resume <id> / claude --resume <id>.
    process = TTYDProcess(
        tab_id="tab-explicit-session",
        port=12370,
        name="Resume Session",
        agent_type=AgentType.CODEX,
        from_persisted_state=False,
        agent_session_id="019f40d9-c6e4-7bd0-82ca-5d88babf205f",
    )
    assert process._has_explicit_session_id is True
    assert process._should_recover(session_exists=False) is True
    # Live tmux session still wins: reattach, no resume.
    assert process._should_recover(session_exists=True) is False


def test_generated_session_id_does_not_recover() -> None:
    # A generated uuid4 placeholder (no explicit session_id) is for pinning
    # only and must NOT trigger recovery of a non-existent session.
    process = TTYDProcess(
        tab_id="tab-generated-session",
        port=12371,
        name="Generated Session",
        agent_type=AgentType.CODEX,
        from_persisted_state=False,
    )
    assert process._has_explicit_session_id is False
    assert process.agent_session_id  # a generated uuid exists for pinning
    assert process._should_recover(session_exists=False) is False


def test_terminal_and_remote_tabs_never_recover() -> None:
    terminal = TTYDProcess(
        tab_id="tab-terminal-no-recover",
        port=12364,
        name="Terminal",
        agent_type=AgentType.TERMINAL,
        from_persisted_state=True,
    )
    assert terminal._should_recover(session_exists=False) is False

    remote = TTYDProcess(
        tab_id="tab-remote-no-recover",
        port=12365,
        name="Remote",
        agent_type=AgentType.CLAUDE,
        target=ExecutionTarget.REMOTE,
        remote_profile_id="profile-x",
        from_persisted_state=True,
    )
    assert remote._should_recover(session_exists=False) is False


def test_claude_recovery_uses_resume_with_fresh_fallback() -> None:
    process = TTYDProcess(
        tab_id="tab-claude-recover",
        port=12366,
        name="Claude Recover",
        agent_type=AgentType.CLAUDE,
        agent_session_id="11111111-2222-3333-4444-555555555555",
        from_persisted_state=True,
    )

    cmd = process._build_ttyd_command(session_exists=False)
    launch = cmd[-1]
    # Resume the exact prior session, falling back to a fresh pinned session.
    assert "--resume 11111111-2222-3333-4444-555555555555" in launch
    assert "||" in launch
    assert "--session-id 11111111-2222-3333-4444-555555555555" in launch


def test_claude_live_session_reattaches_without_resume() -> None:
    process = TTYDProcess(
        tab_id="tab-claude-reattach",
        port=12367,
        name="Claude Reattach",
        agent_type=AgentType.CLAUDE,
        agent_session_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        from_persisted_state=True,
    )

    # tmux session alive (backend restart): tmux new-session -A reattaches and
    # no fresh agent command is appended, so nothing to resume.
    cmd = process._build_ttyd_command(session_exists=True)
    joined = " ".join(cmd)
    assert "--resume" not in joined
    assert "--session-id" not in joined


def test_codex_recovery_starts_fresh_without_verified_id() -> None:
    """BUG-3 fix: an unverified codex tab (freshly-generated placeholder id,
    not yet discovered in any rollout) must NOT use `codex resume --last`
    (which is cwd-scoped and cross-wires same-cwd tabs). Instead start
    fresh; Phase 1C will pin the new sid after launch."""
    process = TTYDProcess(
        tab_id="tab-codex-recover",
        port=12368,
        name="Codex Recover",
        agent_type=AgentType.CODEX,
        solo_mode=True,
        from_persisted_state=True,
    )

    cmd = process._build_ttyd_command(session_exists=False)
    launch = cmd[-1]
    # No resume attempt when the sid is unverified.
    assert "codex resume" not in launch
    assert "resume --last" not in launch
    # Solo flags still apply.
    assert "--ask-for-approval never" in launch
    assert "--sandbox danger-full-access" in launch


def test_codex_recovery_with_pinned_id_resumes_exact_uuid(monkeypatch: MonkeyPatch) -> None:
    """When agent_session_id is a verified codex session, resume by uuid with
    a fresh-codex fallback (no --last cwd-scoped fallback)."""

    # Monkeypatch the index check to treat our test id as verified.
    def _fake_id_in_index(sid: str, cwd=None) -> bool:
        return sid == "019f8e90-79d1-7a92-a165-8075ab17f552"

    monkeypatch.setattr(ttyd_manager_module, "_codex_id_exists", _fake_id_in_index)

    process = TTYDProcess(
        tab_id="tab-codex-pinned",
        port=12369,
        name="Codex Pinned",
        agent_type=AgentType.CODEX,
        solo_mode=True,
        from_persisted_state=True,
        agent_session_id="019f8e90-79d1-7a92-a165-8075ab17f552",
    )

    cmd = process._build_ttyd_command(session_exists=False)
    launch = cmd[-1]
    assert "codex resume 019f8e90-79d1-7a92-a165-8075ab17f552" in launch
    assert "resume --last" not in launch
    assert "||" in launch
    # Solo flags must ride on BOTH branches (resume and fresh fallback).
    assert (
        "codex resume 019f8e90-79d1-7a92-a165-8075ab17f552 --ask-for-approval never --sandbox danger-full-access"
        in launch
    )
    assert "|| codex --ask-for-approval never --sandbox danger-full-access" in launch


def test_codex_recovery_rejects_sid_owned_by_another_cwd(monkeypatch: MonkeyPatch) -> None:
    """A globally existing SID is not resumable when its rollout cwd differs."""
    pinned = "019f8e90-79d1-7a92-a165-8075ab17f552"
    calls = []

    def _fake_id_exists(sid: str, cwd=None) -> bool:
        calls.append((sid, cwd))
        return sid == pinned and cwd == "/owner-workspace"

    monkeypatch.setattr(ttyd_manager_module, "_codex_id_exists", _fake_id_exists)
    process = TTYDProcess(
        tab_id="tab-codex-wrong-cwd",
        port=12380,
        name="Codex Wrong Cwd",
        agent_type=AgentType.CODEX,
        cwd="/different-workspace",
        from_persisted_state=True,
        agent_session_id=pinned,
    )

    launch = process._build_ttyd_command(session_exists=False)[-1]

    assert calls == [(pinned, "/different-workspace")]
    assert "codex resume" not in launch
    assert pinned not in launch


def test_non_solo_codex_recovery_starts_fresh_when_unpinned() -> None:
    """Non-solo codex without a verified sid starts fresh (no --last)."""
    process = TTYDProcess(
        tab_id="tab-codex-nonsolo-recover",
        port=12378,
        name="Codex NonSolo Recover",
        agent_type=AgentType.CODEX,
        solo_mode=False,
        from_persisted_state=True,
    )

    recover_cmd = process._build_ttyd_command(session_exists=False)
    assert "codex resume" not in recover_cmd[-1]
    assert "resume --last" not in recover_cmd[-1]
    # Non-solo must NOT carry solo flags.
    assert "--ask-for-approval" not in recover_cmd[-1]
    assert "--sandbox" not in recover_cmd[-1]
    assert "codex" in recover_cmd[-1]

    # A live session (backend-only restart) must NOT resume — bare reattach.
    live_cmd = process._build_ttyd_command(session_exists=True)
    assert "resume" not in live_cmd[-1]


def test_non_solo_codex_recovery_with_pinned_id_resumes_uuid(monkeypatch: MonkeyPatch) -> None:
    pinned = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    def _fake_id_exists(sid: str, cwd=None) -> bool:
        return sid == pinned

    monkeypatch.setattr(ttyd_manager_module, "_codex_id_exists", _fake_id_exists)

    process = TTYDProcess(
        tab_id="tab-codex-nonsolo-pinned",
        port=12379,
        name="Codex NonSolo Pinned",
        agent_type=AgentType.CODEX,
        solo_mode=False,
        cwd="/workspace",
        from_persisted_state=True,
        agent_session_id=pinned,
    )

    recover_cmd = process._build_ttyd_command(session_exists=False)
    assert f"codex resume {pinned}" in recover_cmd[-1]
    assert "--last" not in recover_cmd[-1]
    assert "--ask-for-approval" not in recover_cmd[-1]
    assert "|| codex" in recover_cmd[-1]


def test_cursor_recovery_uses_resume_uuid() -> None:
    """Cursor CLI is a constructive pin: `agent --resume <uuid>` creates the
    chat store immediately if it doesn't exist, so we ALWAYS pin a stable
    sid and always resume it (with fallback to fresh on failure). Legacy
    cursor `--continue` (BUG-3 class) is gone."""
    process = TTYDProcess(
        tab_id="tab-cursor-recover",
        port=12369,
        name="Cursor Recover",
        agent_type=AgentType.CURSOR,
        from_persisted_state=True,
    )
    # Process should have been assigned a uuid4 sid in __init__
    assert process.agent_session_id

    cmd = process._build_ttyd_command(session_exists=False)
    launch = cmd[-1]
    assert "agent --resume" in launch
    assert "--continue" not in launch
    assert process.agent_session_id in launch


def test_cursor_recovery_rotates_sid_not_verified_for_cwd(monkeypatch: MonkeyPatch) -> None:
    """A Cursor SID from another cwd is replaced with a constructive fresh pin."""
    stale_sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    monkeypatch.setattr(ttyd_manager_module, "_cursor_id_exists", lambda sid, cwd: False)
    process = TTYDProcess(
        tab_id="tab-cursor-wrong-cwd",
        port=12371,
        name="Cursor Wrong Cwd",
        agent_type=AgentType.CURSOR,
        cwd="/different-workspace",
        from_persisted_state=True,
        agent_session_id=stale_sid,
    )

    launch = process._build_ttyd_command(session_exists=False)[-1]

    assert process.agent_session_id != stale_sid
    assert stale_sid not in launch
    assert f"agent --resume {process.agent_session_id}" in launch


def test_cursor_launch_no_double_resume_when_live() -> None:
    """Hot reattach for cursor: no resume flags."""
    process = TTYDProcess(
        tab_id="tab-cursor-hot",
        port=12370,
        name="Cursor Hot",
        agent_type=AgentType.CURSOR,
        from_persisted_state=True,
    )
    cmd = process._build_ttyd_command(session_exists=True)
    joined = " ".join(cmd)
    assert "--resume" not in joined
    assert "--continue" not in joined


def test_agent_session_id_round_trips_through_state(monkeypatch: MonkeyPatch, tmp_path) -> None:
    state_file = tmp_path / "tabs.json"
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", state_file)

    process = TTYDProcess(
        tab_id="tab-roundtrip",
        port=12370,
        name="Roundtrip",
        agent_type=AgentType.CLAUDE,
    )
    original_id = process.agent_session_id
    assert original_id

    # Serialize and persist exactly as TTYDManager._save_state does.
    write_document(state_file, [process.to_dict()])

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {}
    manager._next_port = 10000
    manager._load_state()

    restored = manager.processes["tab-roundtrip"]
    assert restored.agent_session_id == original_id
    # A tab restored from disk is marked as persisted so it can recover.
    assert restored.from_persisted_state is True
    assert restored._should_recover(session_exists=False) is True


# --- Conservative agent_session_id backfill -----------------------------------


def _touch_jsonl(directory, session_id: str, start_epoch: float, mtime: float) -> str:
    """Write a minimal Claude conversation jsonl and set its mtime."""
    path = directory / f"{session_id}.jsonl"
    ts = datetime.utcfromtimestamp(start_epoch).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    path.write_text(json.dumps({"type": "user", "timestamp": ts}) + "\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return str(path)


def test_pick_backfill_single_candidate_within_window(tmp_path) -> None:
    created = 1_000_000.0
    f = _touch_jsonl(tmp_path, "sid-a", created + 10, created + 10)
    chosen = ttyd_manager_module._pick_backfill_session(created, [(10.0, "sid-a", f)])
    assert chosen == "sid-a"


def test_pick_backfill_two_close_candidates_is_ambiguous(tmp_path) -> None:
    created = 1_000_000.0
    f1 = _touch_jsonl(tmp_path, "sid-a", created + 10, created + 10)
    f2 = _touch_jsonl(tmp_path, "sid-b", created + 20, created + 20)
    chosen = ttyd_manager_module._pick_backfill_session(
        created, [(10.0, "sid-a", f1), (20.0, "sid-b", f2)]
    )
    assert chosen is None


def test_pick_backfill_second_far_away_is_picked(tmp_path) -> None:
    created = 1_000_000.0
    f1 = _touch_jsonl(tmp_path, "sid-a", created + 10, created + 10)
    f2 = _touch_jsonl(tmp_path, "sid-b", created + 5000, created + 5000)
    chosen = ttyd_manager_module._pick_backfill_session(
        created, [(10.0, "sid-a", f1), (5000.0, "sid-b", f2)]
    )
    assert chosen == "sid-a"


def test_pick_backfill_best_delta_too_large(tmp_path) -> None:
    created = 1_000_000.0
    f = _touch_jsonl(tmp_path, "sid-a", created + 200, created + 200)
    chosen = ttyd_manager_module._pick_backfill_session(created, [(200.0, "sid-a", f)])
    assert chosen is None


def test_pick_backfill_stale_mtime_is_rejected(tmp_path) -> None:
    created = 1_000_000.0
    # Conversation start is close, but file last modified well before session.
    f = _touch_jsonl(tmp_path, "sid-a", created + 10, created - 100)
    chosen = ttyd_manager_module._pick_backfill_session(created, [(10.0, "sid-a", f)])
    assert chosen is None


def _backfill_manager(monkeypatch: MonkeyPatch, tmp_path, process: TTYDProcess) -> TTYDManager:
    state_file = tmp_path / "tabs.json"
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", state_file)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {process.tab_id: process}
    return manager


def test_backfill_pins_unambiguous_session(monkeypatch: MonkeyPatch, tmp_path) -> None:
    cwd = "/Users/tester/proj"
    projects = tmp_path / ".claude" / "projects" / "-Users-tester-proj"
    projects.mkdir(parents=True)
    created = 1_700_000_000.0
    _touch_jsonl(projects, "real-convo", created + 15, created + 60)

    monkeypatch.setattr(ttyd_manager_module.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_created", lambda _session: created)

    process = TTYDProcess(
        tab_id="tab-old",
        port=12380,
        name="Old Claude",
        cwd=cwd,
        agent_type=AgentType.CLAUDE,
        from_persisted_state=True,
    )
    process.agent_session_id = None

    manager = _backfill_manager(monkeypatch, tmp_path, process)
    manager._backfill_agent_session_ids()

    assert process.agent_session_id == "real-convo"
    # Pinned id persisted so a subsequent reboot can resume.
    saved = read_document((tmp_path / "tabs.json"))
    assert saved["tabs"][0]["agent_session_id"] == "real-convo"


def test_backfill_skips_when_no_live_session(monkeypatch: MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(ttyd_manager_module.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_created", lambda _session: None)

    process = TTYDProcess(
        tab_id="tab-dead",
        port=12381,
        name="Dead Claude",
        cwd="/Users/tester/proj",
        agent_type=AgentType.CLAUDE,
        from_persisted_state=True,
    )
    process.agent_session_id = None

    manager = _backfill_manager(monkeypatch, tmp_path, process)
    manager._backfill_agent_session_ids()

    assert process.agent_session_id is None
    assert not (tmp_path / "tabs.json").exists()


def test_backfill_skips_ambiguous_dir(monkeypatch: MonkeyPatch, tmp_path) -> None:
    cwd = "/Users/tester/proj"
    projects = tmp_path / ".claude" / "projects" / "-Users-tester-proj"
    projects.mkdir(parents=True)
    created = 1_700_000_000.0
    _touch_jsonl(projects, "convo-a", created + 10, created + 30)
    _touch_jsonl(projects, "convo-b", created + 25, created + 40)

    monkeypatch.setattr(ttyd_manager_module.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_created", lambda _session: created)

    process = TTYDProcess(
        tab_id="tab-amb",
        port=12382,
        name="Ambiguous Claude",
        cwd=cwd,
        agent_type=AgentType.CLAUDE,
        from_persisted_state=True,
    )
    process.agent_session_id = None

    manager = _backfill_manager(monkeypatch, tmp_path, process)
    manager._backfill_agent_session_ids()

    assert process.agent_session_id is None
    assert not (tmp_path / "tabs.json").exists()


# --- switch_env (hot-swap env / model for live Claude tabs) ---------------------


class _FakeProcess:
    """Minimal asyncio.subprocess.Process stand-in for tmux respawn calls."""

    def __init__(self, returncode: int = 0, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self):
        return (b"", self._stderr)


def _make_claude_process(
    monkeypatch: MonkeyPatch, solo_mode: bool = False, tmp_path=None
) -> TTYDProcess:
    monkeypatch.setenv("SHELL", "/bin/zsh")
    if tmp_path is not None:
        monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    process = TTYDProcess(
        tab_id="tab-switch-env",
        port=12390,
        name="Switch Env Test",
        solo_mode=solo_mode,
        agent_type=AgentType.CLAUDE,
        env=dict(DEFAULT_CLAUDE_LAUNCH_ENV),
    )
    # Pin a deterministic session id so the command is easy to assert on.
    process.agent_session_id = "test-session-id-abc"
    return process


@pytest.mark.asyncio
async def test_switch_env_rejects_unsupported_agent_types(monkeypatch: MonkeyPatch) -> None:
    # Claude, Codex, and Cursor are supported; terminal is not.
    process = TTYDProcess(
        tab_id="tab-terminal",
        port=12391,
        name="terminal",
        agent_type=AgentType.TERMINAL,
    )
    with pytest.raises(ValueError, match="Claude, Codex, and Cursor tabs"):
        await process.switch_env({"FOO": "bar"})


@pytest.mark.asyncio
async def test_switch_env_rejects_remote_tabs(monkeypatch: MonkeyPatch) -> None:
    process = TTYDProcess(
        tab_id="tab-remote",
        port=12392,
        name="Remote",
        agent_type=AgentType.CLAUDE,
        target=ExecutionTarget.REMOTE,
        remote_profile_id="prof",
    )
    with pytest.raises(ValueError, match="local tabs"):
        await process.switch_env({"ANTHROPIC_MODEL": "x"})


@pytest.mark.asyncio
async def test_switch_env_rejects_stopped_tabs(monkeypatch: MonkeyPatch, tmp_path) -> None:
    process = _make_claude_process(monkeypatch, tmp_path=tmp_path)

    async def _fake_exists(_session: str) -> bool:
        return False

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)

    with pytest.raises(RuntimeError, match="tmux session is not running"):
        await process.switch_env({"ANTHROPIC_MODEL": "claude-sonnet-4-5"})


@pytest.mark.asyncio
async def test_switch_env_chat_session_updates_env_without_tmux(
    monkeypatch: MonkeyPatch, tmp_path
) -> None:
    # CHAT sessions read env per turn via the native transport, so switch_env
    # mutates self.env in place and returns early — no tmux respawn. A stopped
    # tab (no live tmux session) therefore succeeds instead of raising the
    # "tmux session is not running" RuntimeError the TERMINAL path would hit.
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    process = TTYDProcess(
        tab_id="tab-chat-switch",
        port=12393,
        name="Chat Switch Env",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        env=dict(DEFAULT_CLAUDE_LAUNCH_ENV),
    )

    await process.switch_env(
        {**dict(DEFAULT_CLAUDE_LAUNCH_ENV), "ANTHROPIC_MODEL": "claude-opus-4-8"}
    )

    assert process.env["ANTHROPIC_MODEL"] == "claude-opus-4-8"


@pytest.mark.asyncio
async def test_switch_env_chat_cursor_is_supported(monkeypatch: MonkeyPatch, tmp_path) -> None:
    # Cursor CHAT tabs were previously rejected by switch_env; the CHAT branch
    # now supports them alongside Claude and Codex.
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    process = TTYDProcess(
        tab_id="tab-chat-cursor",
        port=12394,
        name="Chat Cursor",
        agent_type=AgentType.CURSOR,
        session_kind=SessionKind.CHAT,
        env={"CURSOR_MODEL": "gpt-5.2"},
    )

    await process.switch_env({"CURSOR_MODEL": "gpt-5.2"})

    assert process.env["CURSOR_MODEL"] == "gpt-5.2"


@pytest.mark.asyncio
async def test_switch_env_chat_preserves_solo_mode_when_omitted(
    monkeypatch: MonkeyPatch, tmp_path
) -> None:
    # solo_mode=None (the default) means "leave solo mode untouched" on the
    # no-respawn CHAT path.
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    process = TTYDProcess(
        tab_id="tab-chat-solo-preserve",
        port=12395,
        name="Chat Solo Preserve",
        solo_mode=True,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        env=dict(DEFAULT_CLAUDE_LAUNCH_ENV),
    )

    await process.switch_env(
        {**dict(DEFAULT_CLAUDE_LAUNCH_ENV), "ANTHROPIC_MODEL": "claude-opus-4-8"},
        solo_mode=None,
    )

    assert process.solo_mode is True


@pytest.mark.asyncio
async def test_switch_env_chat_toggles_solo_mode_when_provided(
    monkeypatch: MonkeyPatch, tmp_path
) -> None:
    # An explicit solo_mode flips the flag even though no tmux respawn runs.
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    process = TTYDProcess(
        tab_id="tab-chat-solo-toggle",
        port=12396,
        name="Chat Solo Toggle",
        solo_mode=False,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        env=dict(DEFAULT_CLAUDE_LAUNCH_ENV),
    )

    await process.switch_env(
        {**dict(DEFAULT_CLAUDE_LAUNCH_ENV), "ANTHROPIC_MODEL": "claude-opus-4-8"},
        solo_mode=True,
    )

    assert process.solo_mode is True


@pytest.mark.asyncio
async def test_switch_env_chat_session_refreshes_launch_settings_file(
    monkeypatch: MonkeyPatch, tmp_path
) -> None:
    # The CHAT branch skips the tmux respawn, but must still refresh the
    # per-tab settings file the native transport passes via --settings so the
    # next one-shot turn picks up the new env.
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    process = TTYDProcess(
        tab_id="tab-chat-switch-write",
        port=12397,
        name="Chat Switch Env Write",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        env=dict(DEFAULT_CLAUDE_LAUNCH_ENV),
    )

    await process.switch_env(
        {**dict(DEFAULT_CLAUDE_LAUNCH_ENV), "ANTHROPIC_MODEL": "claude-opus-4-8"}
    )

    settings_file = tmp_path / "tab-chat-switch-write.settings.json"
    assert settings_file.is_file()
    payload = json.loads(settings_file.read_text(encoding="utf-8"))
    assert payload["env"]["ANTHROPIC_MODEL"] == "claude-opus-4-8"
    assert payload["env"]["CLAUDE_HUB_TAB_ID"] == "tab-chat-switch-write"
    assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600


def test_chat_tab_creation_writes_launch_settings_file(monkeypatch: MonkeyPatch, tmp_path) -> None:
    # A CHAT tab must have its per-tab settings file from creation so the very
    # first one-shot turn already carries the tab env at CLI precedence.
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    TTYDProcess(
        tab_id="tab-chat-create",
        port=12398,
        name="Chat Create",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        env=dict(DEFAULT_CLAUDE_LAUNCH_ENV),
    )

    settings_file = tmp_path / "tab-chat-create.settings.json"
    assert settings_file.is_file()
    payload = json.loads(settings_file.read_text(encoding="utf-8"))
    assert payload["env"]["ANTHROPIC_BASE_URL"] == DEFAULT_CLAUDE_LAUNCH_ENV["ANTHROPIC_BASE_URL"]
    assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600


def test_remote_and_terminal_tabs_do_not_write_launch_settings_file(
    monkeypatch: MonkeyPatch, tmp_path
) -> None:
    # Remote tabs receive env over the SSH launch path, not a local settings
    # file; non-Claude tabs have no Claude settings file either.
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    TTYDProcess(
        tab_id="tab-remote-no-write",
        port=12399,
        name="Remote No Write",
        agent_type=AgentType.CLAUDE,
        target=ExecutionTarget.REMOTE,
        remote_profile_id="prof",
        env=dict(DEFAULT_CLAUDE_LAUNCH_ENV),
    )
    TTYDProcess(
        tab_id="tab-terminal-agent-no-write",
        port=12400,
        name="Terminal Agent No Write",
        agent_type=AgentType.TERMINAL,
        env={"FOO": "bar"},
    )

    assert not (tmp_path / "tab-remote-no-write.settings.json").exists()
    assert not (tmp_path / "tab-terminal-agent-no-write.settings.json").exists()


@pytest.mark.asyncio
async def test_switch_env_non_solo_respawn_command(monkeypatch: MonkeyPatch, tmp_path) -> None:
    process = _make_claude_process(monkeypatch, solo_mode=False, tmp_path=tmp_path)
    new_env = {
        "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
        "ANTHROPIC_MODEL": "claude-sonnet-4-5",
    }
    captured: dict = {}

    async def _fake_exists(_session: str) -> bool:
        return True

    async def _fake_spawn(*args, **kwargs):
        captured["args"] = args
        return _FakeProcess(0)

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_spawn, raising=False
    )

    await process.switch_env(new_env)

    args = captured["args"]
    assert args[0] == "tmux"
    assert "respawn-pane" in args
    assert "-k" in args
    lc_index = args.index("-lc")
    respawn_cmd = args[lc_index + 1]

    assert "IS_SANDBOX=1" not in respawn_cmd
    assert "--dangerously-skip-permissions" not in respawn_cmd
    assert "claude" in respawn_cmd
    assert "--resume test-session-id-abc" in respawn_cmd
    assert "--session-id test-session-id-abc" in respawn_cmd
    assert "||" in respawn_cmd
    assert "--model claude-sonnet-4-5" in respawn_cmd
    assert process.env["ANTHROPIC_MODEL"] == "claude-sonnet-4-5"
    assert process.solo_mode is False


@pytest.mark.asyncio
async def test_switch_env_solo_respawn_command(monkeypatch: MonkeyPatch, tmp_path) -> None:
    process = _make_claude_process(monkeypatch, solo_mode=True, tmp_path=tmp_path)
    new_env = dict(DEFAULT_CLAUDE_LAUNCH_ENV)
    new_env["ANTHROPIC_MODEL"] = "claude-opus-4-5"
    captured: dict = {}

    async def _fake_exists(_session: str) -> bool:
        return True

    async def _fake_spawn(*args, **kwargs):
        captured["args"] = args
        return _FakeProcess(0)

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_spawn, raising=False
    )

    await process.switch_env(new_env)

    args = captured["args"]
    lc_index = args.index("-lc")
    respawn_cmd = args[lc_index + 1]

    assert "IS_SANDBOX=1 claude --dangerously-skip-permissions" in respawn_cmd
    assert "--resume test-session-id-abc" in respawn_cmd
    assert "--model claude-opus-4-5" in respawn_cmd
    assert respawn_cmd.rstrip().endswith("; exec /bin/zsh")
    assert process.solo_mode is True


@pytest.mark.asyncio
async def test_switch_env_toggles_solo_mode(monkeypatch: MonkeyPatch, tmp_path) -> None:
    process = _make_claude_process(monkeypatch, solo_mode=False, tmp_path=tmp_path)
    captured: dict = {}

    async def _fake_exists(_session: str) -> bool:
        return True

    async def _fake_spawn(*args, **kwargs):
        captured["args"] = args
        return _FakeProcess(0)

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_spawn, raising=False
    )

    await process.switch_env(dict(DEFAULT_CLAUDE_LAUNCH_ENV), solo_mode=True)

    args = captured["args"]
    lc_index = args.index("-lc")
    respawn_cmd = args[lc_index + 1]
    assert "IS_SANDBOX=1 claude --dangerously-skip-permissions" in respawn_cmd
    assert process.solo_mode is True


@pytest.mark.asyncio
async def test_switch_env_propagates_tmux_failure(monkeypatch: MonkeyPatch, tmp_path) -> None:
    process = _make_claude_process(monkeypatch, tmp_path=tmp_path)

    async def _fake_exists(_session: str) -> bool:
        return True

    async def _fake_spawn(*args, **kwargs):
        return _FakeProcess(1, stderr=b"tmux: failed")

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_spawn, raising=False
    )

    with pytest.raises(RuntimeError, match="tmux: failed"):
        await process.switch_env(dict(DEFAULT_CLAUDE_LAUNCH_ENV))

    # Rollback must restore in-memory state to the previous env/solo so the
    # still-running pane matches what the Python object thinks is active.
    assert process.solo_mode is False
    assert process.env["ANTHROPIC_MODEL"] == DEFAULT_CLAUDE_LAUNCH_ENV["ANTHROPIC_MODEL"]


@pytest.mark.asyncio
async def test_switch_env_rolls_back_on_spawn_exception(monkeypatch: MonkeyPatch, tmp_path) -> None:
    process = _make_claude_process(monkeypatch, tmp_path=tmp_path)

    async def _fake_exists(_session: str) -> bool:
        return True

    async def _fake_spawn(*args, **kwargs):
        raise OSError("spawn failed")

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_spawn, raising=False
    )

    with pytest.raises(OSError, match="spawn failed"):
        await process.switch_env({"ANTHROPIC_MODEL": "should-not-stick"})

    assert process.env["ANTHROPIC_MODEL"] == DEFAULT_CLAUDE_LAUNCH_ENV["ANTHROPIC_MODEL"]


@pytest.mark.asyncio
async def test_switch_env_manager_persists_state(monkeypatch: MonkeyPatch, tmp_path) -> None:
    state_file = tmp_path / "tabs.json"
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", state_file)
    # Also redirect launch-env writes to tmp_path so we don't leak files.
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path / "launch_env")
    monkeypatch.setenv("SHELL", "/bin/zsh")

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {}
    manager._next_port = 12400
    manager._tab_order = []
    manager._status_snapshots = {}
    manager._status_cache = {}
    manager._start_locks = {}

    process = TTYDProcess(
        tab_id="tab-persist",
        port=12400,
        name="Persist Test",
        agent_type=AgentType.CLAUDE,
    )
    process.agent_session_id = "persist-sid"
    manager.processes[process.tab_id] = process
    manager._tab_order.append(process.tab_id)

    new_env = {"ANTHROPIC_MODEL": "new-model", "ANTHROPIC_BASE_URL": "https://example.com"}

    async def _fake_exists(_session: str) -> bool:
        return True

    async def _fake_spawn(*args, **kwargs):
        return _FakeProcess(0)

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_spawn, raising=False
    )

    result = await manager.switch_env(process.tab_id, new_env, solo_mode=True)

    assert result.solo_mode is True
    assert result.env["ANTHROPIC_MODEL"] == "new-model"
    assert document_exists(state_file)
    saved = read_document(state_file)["tabs"]
    assert len(saved) == 1
    assert saved[0]["id"] == process.tab_id
    assert saved[0]["solo_mode"] is True
    assert saved[0]["env"]["ANTHROPIC_MODEL"] == "new-model"


def _make_codex_process(
    monkeypatch: MonkeyPatch, solo_mode: bool = False, tmp_path=None, env: dict | None = None
) -> TTYDProcess:
    monkeypatch.setenv("SHELL", "/bin/zsh")
    if tmp_path is not None:
        monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    process = TTYDProcess(
        tab_id="tab-codex-switch",
        port=12490,
        name="Codex Switch Env Test",
        solo_mode=solo_mode,
        agent_type=AgentType.CODEX,
        env=env or {},
    )
    return process


@pytest.mark.asyncio
async def test_switch_env_codex_non_solo_respawn_command(
    monkeypatch: MonkeyPatch, tmp_path
) -> None:
    process = _make_codex_process(monkeypatch, solo_mode=False, tmp_path=tmp_path)
    new_env = {"OPENAI_API_KEY": "test-key"}
    captured: dict = {}

    async def _fake_exists(_session: str) -> bool:
        return True

    async def _fake_spawn(*args, **kwargs):
        captured["args"] = args
        return _FakeProcess(0)

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_spawn, raising=False
    )

    await process.switch_env(new_env)

    args = captured["args"]
    assert args[0] == "tmux"
    assert "respawn-pane" in args
    lc_index = args.index("-lc")
    respawn_cmd = args[lc_index + 1]

    assert "--ask-for-approval" not in respawn_cmd
    assert "--sandbox" not in respawn_cmd
    # Unpinned codex starts fresh (no --last, no --resume).
    assert "codex resume" not in respawn_cmd
    assert "resume --last" not in respawn_cmd
    assert "||" not in respawn_cmd
    assert respawn_cmd.rstrip().endswith("; exec /bin/zsh")
    assert process.solo_mode is False
    assert process.env["OPENAI_API_KEY"] == "test-key"


@pytest.mark.asyncio
async def test_switch_env_codex_solo_respawn_command(monkeypatch: MonkeyPatch, tmp_path) -> None:
    process = _make_codex_process(monkeypatch, solo_mode=True, tmp_path=tmp_path)
    new_env = {"OPENAI_API_KEY": "test-key"}
    captured: dict = {}

    async def _fake_exists(_session: str) -> bool:
        return True

    async def _fake_spawn(*args, **kwargs):
        captured["args"] = args
        return _FakeProcess(0)

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_spawn, raising=False
    )

    await process.switch_env(new_env)

    args = captured["args"]
    lc_index = args.index("-lc")
    respawn_cmd = args[lc_index + 1]

    assert "codex --ask-for-approval never --sandbox danger-full-access" in respawn_cmd
    # Unpinned solo codex: starts fresh (no --last, no resume attempt).
    assert "codex resume" not in respawn_cmd
    assert "resume --last" not in respawn_cmd
    assert "||" not in respawn_cmd
    assert respawn_cmd.rstrip().endswith("; exec /bin/zsh")
    assert process.solo_mode is True


@pytest.mark.asyncio
async def test_switch_env_codex_toggles_solo_mode(monkeypatch: MonkeyPatch, tmp_path) -> None:
    process = _make_codex_process(monkeypatch, solo_mode=False, tmp_path=tmp_path)
    captured: dict = {}

    async def _fake_exists(_session: str) -> bool:
        return True

    async def _fake_spawn(*args, **kwargs):
        captured["args"] = args
        return _FakeProcess(0)

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_spawn, raising=False
    )

    await process.switch_env({"FOO": "bar"}, solo_mode=True)

    args = captured["args"]
    lc_index = args.index("-lc")
    respawn_cmd = args[lc_index + 1]

    assert "--ask-for-approval never" in respawn_cmd
    assert "--sandbox danger-full-access" in respawn_cmd
    # Toggling into solo for unpinned codex: starts fresh with solo flags.
    assert "codex resume" not in respawn_cmd
    assert "resume --last" not in respawn_cmd
    assert process.solo_mode is True


@pytest.mark.asyncio
async def test_switch_env_codex_rolls_back_on_failure(monkeypatch: MonkeyPatch, tmp_path) -> None:
    process = _make_codex_process(monkeypatch, solo_mode=False, tmp_path=tmp_path)

    async def _fake_exists(_session: str) -> bool:
        return True

    async def _fake_spawn(*args, **kwargs):
        return _FakeProcess(1, stderr=b"tmux: failed")

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_spawn, raising=False
    )

    with pytest.raises(RuntimeError, match="tmux: failed"):
        await process.switch_env({"NEW_VAR": "new-value"}, solo_mode=True)

    # Rollback must restore state
    assert process.solo_mode is False
    assert "NEW_VAR" not in process.env


@pytest.mark.asyncio
async def test_switch_env_codex_with_pinned_id_resumes_uuid(
    monkeypatch: MonkeyPatch, tmp_path
) -> None:
    """AC6: switch_env (hot-swap) for codex uses `codex resume <uuid>` when a
    verified session id is pinned, not `--last`."""
    pinned = "11111111-2222-3333-4444-555555555555"

    def _fake_id_exists(sid: str, cwd=None) -> bool:
        return sid == pinned

    monkeypatch.setattr(ttyd_manager_module, "_codex_id_exists", _fake_id_exists)

    process = TTYDProcess(
        tab_id="tab-codex-switch-pinned",
        port=12499,
        name="Codex Switch Pinned",
        solo_mode=True,
        agent_type=AgentType.CODEX,
        env={},
        agent_session_id=pinned,
    )
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path)
    captured: dict = {}

    async def _fake_exists(_session: str) -> bool:
        return True

    async def _fake_spawn(*args, **kwargs):
        captured["args"] = args
        return _FakeProcess(0)

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _fake_exists)
    monkeypatch.setattr(
        ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_spawn, raising=False
    )

    await process.switch_env({"OPENAI_API_KEY": "test-key"})

    args = captured["args"]
    lc_index = args.index("-lc")
    respawn_cmd = args[lc_index + 1]

    assert f"codex resume {pinned}" in respawn_cmd
    assert "resume --last" not in respawn_cmd
    assert "|| codex" in respawn_cmd
    # Solo flags must ride on both branches, just like the launch path.
    assert (
        f"codex resume {pinned} --ask-for-approval never --sandbox danger-full-access"
        in respawn_cmd
    )
    assert "|| codex --ask-for-approval never --sandbox danger-full-access" in respawn_cmd


@pytest.mark.asyncio
async def test_switch_env_manager_missing_tab_raises(monkeypatch: MonkeyPatch, tmp_path) -> None:
    state_file = tmp_path / "tabs.json"
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", state_file)
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", tmp_path / "launch_env")
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {}
    manager._next_port = 12500
    manager._tab_order = []
    manager._status_snapshots = {}
    manager._status_cache = {}
    manager._start_locks = {}
    with pytest.raises(KeyError):
        await manager.switch_env("nonexistent", {"X": "Y"})


# --- Codex session-id pinning and discovery ----------------------------------


def test_parse_session_meta_new_payload_format() -> None:
    """_parse_session_meta: canonical format is {type:session_meta, payload:{id, cwd, timestamp}}.
    id (not session_id) is the canonical sid; session_id is parent thread on forks."""
    meta = {
        "timestamp": "2026-07-23T10:00:00.000Z",
        "type": "session_meta",
        "payload": {
            "id": "019f8e90-79d1-7a92-a165-8075ab17f552",
            "session_id": "parent-thread-id-on-fork",
            "cwd": "/Users/example/claude_hub",
            "timestamp": "2026-07-23T10:00:00.000Z",
        },
    }
    sid, epoch, cwd, thread_source = ttyd_manager_module._parse_session_meta(json.dumps(meta))
    assert sid == "019f8e90-79d1-7a92-a165-8075ab17f552"
    assert cwd == "/Users/example/claude_hub"
    assert epoch is not None
    assert abs(epoch - datetime(2026, 7, 23, 10, 0, 0, tzinfo=timezone.utc).timestamp()) < 1.0
    assert thread_source == ""


def test_parse_session_meta_legacy_flat_format() -> None:
    """Legacy flat format (no payload wrapper) is still parsed defensively."""
    meta = {
        "session_id": "legacy-sid",
        "cwd": "/legacy",
        "timestamp": "2026-01-01T00:00:00Z",
    }
    sid, epoch, cwd, thread_source = ttyd_manager_module._parse_session_meta(json.dumps(meta))
    assert sid == "legacy-sid"
    assert cwd == "/legacy"
    assert epoch is not None
    assert thread_source == ""


def test_parse_session_meta_bad_line_returns_none() -> None:
    assert ttyd_manager_module._parse_session_meta("not json") == (None, None, None, "")
    assert ttyd_manager_module._parse_session_meta("") == (None, None, None, "")
    assert ttyd_manager_module._parse_session_meta("{}") == (None, None, None, "")


def test_codex_scan_sessions_walks_active_and_archived(monkeypatch: MonkeyPatch, tmp_path) -> None:
    """_codex_scan_sessions walks sessions/** and archived_sessions/** (flat),
    returning a dict sid -> ScanEntry."""
    codex_home = tmp_path / "codex_home"
    active_dir = codex_home / "sessions" / "2026" / "07" / "23"
    archived_dir = codex_home / "archived_sessions"
    active_dir.mkdir(parents=True)
    archived_dir.mkdir(parents=True)
    monkeypatch.setattr(ttyd_manager_module, "_codex_home_dir", lambda: codex_home)

    def _rollout(sid: str, cwd: str, dir_path: Path, ts: str, content_suffix: str = "") -> None:
        ts_safe = ts.replace(":", "-")
        path = dir_path / f"rollout-{ts_safe}-{sid}.jsonl"
        meta = {
            "timestamp": ts,
            "type": "session_meta",
            "payload": {"session_id": sid, "id": sid, "timestamp": ts, "cwd": cwd},
        }
        path.write_text(json.dumps(meta) + "\n" + content_suffix, encoding="utf-8")

    sid_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    sid_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    _rollout(sid_a, "/a", active_dir, "2026-07-23T10:00:00Z")
    _rollout(sid_b, "/b", archived_dir, "2026-06-01T10:00:00Z")

    scan = ttyd_manager_module._codex_scan_sessions()
    assert set(scan.keys()) == {sid_a, sid_b}
    assert scan[sid_a].cwd == "/a"
    assert scan[sid_b].cwd == "/b"
    assert scan[sid_a].is_archived is False
    assert scan[sid_b].is_archived is True
    assert scan[sid_a].size > 0


def test_diff_scans_classifies_new_appended_attr() -> None:
    """_diff_scans returns 'new' for unseen sids, 'appended' for grew-size+mtime,
    'attr_changed' otherwise."""
    import time as _time

    def _entry(sid: str, size: int, mtime_ns: int, cwd: str = "/x") -> ScanEntry:
        return ScanEntry(
            path=f"/{sid}.jsonl",
            mtime_ns=mtime_ns,
            size=size,
            cwd=cwd,
            ts=_time.time(),
            is_archived=False,
        )

    pre = {
        "a": _entry("a", 100, 1000),
        "b": _entry("b", 200, 2000),
        "c": _entry("c", 300, 3000),
    }
    post = {
        # a: appended (size+mtime both grew)
        "a": _entry("a", 200, 2000),
        # b: attr_changed (mtime changed but size same)
        "b": _entry("b", 200, 2100),
        # c: unchanged -> absent from diff
        "c": _entry("c", 300, 3000),
        # d: new
        "d": _entry("d", 50, 4000),
    }
    diff = ttyd_manager_module._diff_scans(pre, post)
    assert diff == {"a": "appended", "b": "attr_changed", "d": "new"}


def test_claude_defensive_session_id_when_missing() -> None:
    """_claude_session_arg generates an id if agent_session_id is somehow None."""
    process = TTYDProcess(
        tab_id="tab-claude-noid",
        port=12400,
        name="Claude NoId",
        agent_type=AgentType.CLAUDE,
    )
    # Force None to simulate a corrupted/legacy tab
    process.agent_session_id = None
    arg = process._claude_session_arg()
    assert arg.startswith(" --session-id ")
    assert process.agent_session_id is not None


def test_codex_agent_type_change_resets_session_id() -> None:
    """Switching agent_type resets agent_session_id appropriately."""
    process = TTYDProcess(
        tab_id="tab-type-switch",
        port=12401,
        name="Type Switch",
        agent_type=AgentType.CLAUDE,
        agent_session_id="my-claude-session",
    )
    assert process.agent_session_id == "my-claude-session"

    # Simulate what update_tab does: detect type change, reset id
    new_type = AgentType.CODEX
    if process.agent_type != new_type:
        process.agent_session_id = None
        if new_type in (AgentType.CLAUDE, AgentType.CODEX):
            process.agent_session_id = str(uuid.uuid4())
        process.agent_type = new_type
    assert process.agent_type == AgentType.CODEX
    assert process.agent_session_id is not None
    assert process.agent_session_id != "my-claude-session"


def test_codex_id_exists_finds_session_by_rollout(monkeypatch: MonkeyPatch, tmp_path) -> None:
    """_codex_id_exists is rollout-based (not index-based), because
    session_index.jsonl only records interactive/VSCode sessions and never
    CLI-launched sessions (source=cli, which is what Claude Hub spawns)."""
    codex_home = tmp_path / "codex_home"
    active_dir = codex_home / "sessions" / "2026" / "07" / "23"
    archived_dir = codex_home / "archived_sessions"
    active_dir.mkdir(parents=True)
    archived_dir.mkdir(parents=True)
    monkeypatch.setattr(ttyd_manager_module, "_codex_home_dir", lambda: codex_home)

    assert ttyd_manager_module._codex_id_exists("00000000-0000-0000-0000-000000000000") is False
    assert ttyd_manager_module._codex_id_in_index is ttyd_manager_module._codex_id_exists

    def _rollout(sid: str, cwd: str, dir_path: Path, ts: str) -> None:
        ts_safe = ts.replace(":", "-")
        path = dir_path / f"rollout-{ts_safe}-{sid}.jsonl"
        meta = {
            "timestamp": ts,
            "type": "session_meta",
            "payload": {"session_id": sid, "id": sid, "timestamp": ts, "cwd": cwd},
        }
        path.write_text(json.dumps(meta) + "\n", encoding="utf-8")

    real_sid = "019f8e90-79d1-7a92-a165-8075ab17f552"
    other_cwd_sid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    archived_sid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    _rollout(real_sid, "/workspace", active_dir, "2026-07-23T10:00:00Z")
    _rollout(other_cwd_sid, "/other", active_dir, "2026-07-23T10:01:00Z")
    _rollout(archived_sid, "/workspace", archived_dir, "2026-06-01T10:00:00Z")

    assert ttyd_manager_module._codex_id_exists(real_sid, cwd="/workspace") is True
    assert ttyd_manager_module._codex_id_exists(real_sid, cwd="/other") is False
    assert ttyd_manager_module._codex_id_exists(real_sid) is True
    assert ttyd_manager_module._codex_id_exists(archived_sid, cwd="/workspace") is True
    assert ttyd_manager_module._codex_id_exists("deadbeef-dead-dead-dead-deaddeaaaaad") is False


def test_resume_quarantined_round_trips_through_state(monkeypatch: MonkeyPatch, tmp_path) -> None:
    """resume_quarantined persists through tabs.json and defaults False for
    legacy state files that pre-date the field."""
    state_file = tmp_path / "tabs.json"
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", state_file)

    quarantined = TTYDProcess(
        tab_id="tab-q",
        port=12403,
        name="Quarantined",
        agent_type=AgentType.CODEX,
        agent_session_id="quarantined-sid",
        resume_quarantined=True,
    )
    assert quarantined.resume_quarantined is True

    fresh = TTYDProcess(tab_id="tab-f", port=12404, name="Fresh", agent_type=AgentType.CODEX)
    assert fresh.resume_quarantined is False

    write_document(state_file, [quarantined.to_dict(), fresh.to_dict()])

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {}
    manager._next_port = 10000
    manager._load_state()

    assert manager.processes["tab-q"].resume_quarantined is True
    assert manager.processes["tab-f"].resume_quarantined is False

    # Legacy state (no resume_quarantined key) must default to False.
    legacy_state = [
        {
            "id": "tab-legacy",
            "name": "Legacy",
            "shell": "codex",
            "cwd": "/x",
            "solo_mode": False,
            "agent_type": "codex",
            "target": "local",
            "port": 12405,
            "created_at": "2026-01-01T00:00:00",
            "agent_session_id": "legacy-sid",
        }
    ]
    write_document(state_file, legacy_state)
    manager2 = TTYDManager.__new__(TTYDManager)
    manager2._maso_archive_source = None
    manager2.processes = {}
    manager2._next_port = 10000
    manager2._load_state()
    assert manager2.processes["tab-legacy"].resume_quarantined is False


def test_legacy_missing_session_kind_reloads_as_terminal(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Legacy persisted tabs (no ``session_kind`` key) are managed task TUI
    runners on the Hub control plane. They must reload as ``SessionKind.TERMINAL``
    so they keep raw TUI semantics — never auto-promoted to the native/inert
    Chat surface. An old persisted ``session_kind=agent`` migrates to Chat."""
    state_file = tmp_path / "tabs.json"
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", state_file)

    legacy_state = [
        {
            "id": "tab-legacy-claude",
            "name": "Legacy Claude",
            "shell": "claude",
            "cwd": "/x",
            "solo_mode": False,
            "agent_type": "claude",
            "target": "local",
            "port": 12410,
            "created_at": "2026-01-01T00:00:00",
            "workspace_id": "ws-1",
        },
        {
            "id": "tab-legacy-codex",
            "name": "Legacy Codex",
            "shell": "codex",
            "cwd": "/x",
            "solo_mode": False,
            "agent_type": "codex",
            "target": "local",
            "port": 12411,
            "created_at": "2026-01-01T00:00:00",
            "workspace_id": "ws-1",
        },
        {
            "id": "tab-explicit-agent",
            "name": "Legacy Explicit Agent",
            "shell": "claude",
            "cwd": "/x",
            "solo_mode": False,
            "agent_type": "claude",
            "target": "local",
            "port": 12412,
            "created_at": "2026-01-01T00:00:00",
            "session_kind": "agent",
            "chat_mode": "plan",
        },
        {
            "id": "tab-managed-explicit-chat",
            "name": "Legacy Managed Chat",
            "shell": "claude",
            "cwd": "/x",
            "solo_mode": False,
            "agent_type": "claude",
            "target": "local",
            "port": 12413,
            "created_at": "2026-01-01T00:00:00",
            "session_kind": "chat",
            "chat_mode": "plan",
            "workspace_id": "ws-1",
            "workspace_role": "worker",
        },
    ]
    write_document(state_file, legacy_state)

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {}
    manager._next_port = 10000
    manager._load_state()

    # Legacy rows (no session_kind) default to TERMINAL regardless of
    # agent_type or workspace_id — they are managed task runners.
    assert manager.processes["tab-legacy-claude"].session_kind == SessionKind.TERMINAL
    assert manager.processes["tab-legacy-codex"].session_kind == SessionKind.TERMINAL
    # The retired persisted value is upgraded at the load boundary.
    assert manager.processes["tab-explicit-agent"].session_kind == SessionKind.CHAT
    assert manager.processes["tab-explicit-agent"].chat_mode == ChatMode.PLAN
    # Explicit Chat stays Chat, including its mode, when Workspace metadata is present.
    managed = manager.processes["tab-managed-explicit-chat"]
    assert managed.session_kind == SessionKind.CHAT
    assert managed.chat_mode == ChatMode.PLAN
    assert managed.is_managed_chat is True


def test_agent_session_id_verified_round_trips_through_state(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """``agent_session_id_verified`` must persist through ``tabs.json`` and
    reload correctly. A verified id seeds ``_conversation_id_verified=True``
    on cold restart so the first turn uses ``--resume``; an unverified
    constructive id uses ``--session-id``."""
    state_file = tmp_path / "tabs.json"
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", state_file)

    verified = TTYDProcess(
        tab_id="tab-verified",
        port=12420,
        name="Verified",
        agent_type=AgentType.CLAUDE,
        agent_session_id="verified-sid",
        agent_session_id_verified=True,
    )
    unverified = TTYDProcess(
        tab_id="tab-unverified",
        port=12421,
        name="Unverified",
        agent_type=AgentType.CLAUDE,
        agent_session_id="unverified-sid",
        agent_session_id_verified=False,
    )

    write_document(state_file, [verified.to_dict(), unverified.to_dict()])

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {}
    manager._next_port = 10000
    manager._load_state()

    assert manager.processes["tab-verified"].agent_session_id_verified is True
    assert manager.processes["tab-verified"].agent_session_id == "verified-sid"
    assert manager.processes["tab-unverified"].agent_session_id_verified is False
    assert manager.processes["tab-unverified"].agent_session_id == "unverified-sid"

    # Legacy state (no agent_session_id_verified key) defaults to False.
    legacy_state = [
        {
            "id": "tab-legacy",
            "name": "Legacy",
            "shell": "claude",
            "cwd": "/x",
            "solo_mode": False,
            "agent_type": "claude",
            "target": "local",
            "port": 12422,
            "created_at": "2026-01-01T00:00:00",
            "agent_session_id": "legacy-sid",
        }
    ]
    write_document(state_file, legacy_state)
    manager2 = TTYDManager.__new__(TTYDManager)
    manager2._maso_archive_source = None
    manager2.processes = {}
    manager2._next_port = 10000
    manager2._load_state()
    assert manager2.processes["tab-legacy"].agent_session_id_verified is False


def test_codex_quarantined_does_not_issue_resume() -> None:
    """A quarantined codex tab starts fresh (no resume at all)."""
    process = TTYDProcess(
        tab_id="tab-q",
        port=12406,
        name="Quarantined",
        agent_type=AgentType.CODEX,
        from_persisted_state=True,
        agent_session_id="old-bad-sid",
        resume_quarantined=True,
    )
    cmd = process._build_ttyd_command(session_exists=False)
    launch = cmd[-1]
    assert "codex resume" not in launch
    assert "old-bad-sid" not in launch


def test_tmux_kill_session_raises_when_session_survives(monkeypatch: MonkeyPatch) -> None:
    """Ownership quarantine must not claim success while tmux is still live."""

    class _FakeProc:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def _fake_exec(*args, **kwargs):
        return _FakeProc()

    async def _still_exists(session_name: str) -> bool:
        return session_name == "claude-hub-live"

    monkeypatch.setattr(ttyd_manager_module.asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", _still_exists)

    async def _exercise() -> None:
        with pytest.raises(RuntimeError, match="still exists after kill-session"):
            await ttyd_manager_module._tmux_kill_session("claude-hub-live")

    _run_coro_in_isolated_thread(_exercise())


def test_delete_tab_keeps_process_registered_when_teardown_fails(
    monkeypatch: MonkeyPatch,
) -> None:
    """A failed tmux teardown must remain visible so reconciliation can retry it."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._start_locks = {}
    process = SimpleNamespace(tmux_session="claude-hub-deadbeef", created_at=datetime.now())

    async def _failed_stop(*, kill_tmux: bool = False) -> None:
        assert kill_tmux is True
        raise RuntimeError("tmux still alive")

    process.stop = _failed_stop
    manager.processes = {"deadbeef-tab": cast(TTYDProcess, process)}
    manager._tab_order = ["deadbeef-tab"]

    async def _exercise() -> None:
        with pytest.raises(RuntimeError, match="tmux still alive"):
            await manager.delete_tab("deadbeef-tab")

    _run_coro_in_isolated_thread(_exercise())

    assert manager.processes["deadbeef-tab"] is process
    assert manager._tab_order == ["deadbeef-tab"]


def test_delete_tab_discards_structured_stream_via_tailer(
    monkeypatch: MonkeyPatch,
) -> None:
    """Delegate artifact removal after fencing/retirement, not directly to the cache."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._start_locks = {}
    process = SimpleNamespace(tmux_session="claude-hub-deadbeef", created_at=datetime.now())

    async def _ok_stop(*, kill_tmux: bool = False) -> None:
        assert kill_tmux is True

    process.stop = _ok_stop
    manager.processes = {"deadbeef-tab": cast(TTYDProcess, process)}
    manager._tab_order = ["deadbeef-tab"]

    discard_calls: list[tuple[str, str]] = []

    async def _fake_discard(workspace_id: str, session_id: str) -> None:
        discard_calls.append((workspace_id, session_id))

    tailer_module = importlib.import_module("claude_hub.services.agent_stream.tailer")
    monkeypatch.setattr(tailer_module, "discard_retired_session_artifacts", _fake_discard)

    # Prove the direct attachment-store clear is NOT used: if it were, this
    # spy would record a call.
    clear_calls: list[str] = []

    async def _fake_clear(self) -> None:
        clear_calls.append(self.session_id)

    attachments_module = importlib.import_module("claude_hub.services.agent_stream.attachments")
    monkeypatch.setattr(
        attachments_module.AgentStreamAttachmentStore,
        "clear",
        _fake_clear,
    )

    async def _exercise() -> None:
        ok = await manager.delete_tab("deadbeef-tab")
        assert ok is True

    _run_coro_in_isolated_thread(_exercise())

    # delete_tab must route through the retired-artifact helper with the
    # terminal-tabs workspace and the tab-scoped session id.
    assert discard_calls == [("terminal-tabs", "terminal-tab-deadbeef-tab")]
    # The attachment store must not be cleared directly from delete_tab;
    # The retired-artifact helper owns that step after durable retirement.
    assert clear_calls == []


def test_startup_prunes_only_old_unpersisted_managed_tmux(
    monkeypatch: MonkeyPatch,
) -> None:
    """Cold start removes old managed-prefix tmux sessions with no tabs.json owner."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {
        "owned-tab": cast(TTYDProcess, SimpleNamespace(tmux_session="claude-hub-a1b2c3d4")),
    }
    now = 10_000.0

    async def _fake_list() -> dict[str, float]:
        return {
            "claude-hub-a1b2c3d4": now - 500,  # persisted owner: keep
            "claude-hub-deadbeef": now - 500,  # old orphan: prune
            "claude-hub-feedface": now - 10,  # fresh create race: keep
            "claude-hub-nothexzz": now - 500,  # not our exact namespace: keep
            "unrelated-session": now - 500,  # unrelated tmux: keep
        }

    killed: list[str] = []

    async def _fake_kill(session_name: str) -> None:
        killed.append(session_name)

    monkeypatch.setattr(ttyd_manager_module, "_tmux_list_session_created", _fake_list)
    monkeypatch.setattr(ttyd_manager_module, "_tmux_kill_session", _fake_kill)
    monkeypatch.setattr(ttyd_manager_module.time, "time", lambda: now)

    async def _exercise() -> None:
        pruned = await manager._prune_orphan_tmux_sessions(grace_seconds=60.0)
        assert pruned == ["claude-hub-deadbeef"]

    _run_coro_in_isolated_thread(_exercise())
    assert killed == ["claude-hub-deadbeef"]


def test_hot_restart_reattaches_only_tabs_with_surviving_tmux(
    monkeypatch: MonkeyPatch,
) -> None:
    """A backend-only reload must not resurrect every historical saved tab."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    started: list[str] = []
    ensured: list[str] = []

    class FakeProcess:
        def __init__(
            self,
            tab_id: str,
            agent_type: AgentType,
            target: ExecutionTarget = ExecutionTarget.LOCAL,
        ) -> None:
            self.tab_id = tab_id
            self.tmux_session = f"claude-hub-{tab_id}"
            self.agent_type = agent_type
            self.target = target
            self.agent_session_id = "pinned-session"
            self.is_managed_chat = False
            self.resume_quarantined = False
            self.cwd = "/tmp"
            self.is_active = False
            self.archived = False
            self.archived_at = None

        async def start(self) -> None:
            started.append(self.tab_id)
            self.is_active = True

        async def ensure_tmux_session(self) -> bool:
            ensured.append(self.tab_id)
            return True

    live = FakeProcess("live0001", AgentType.CLAUDE)
    stopped_cursor = FakeProcess("cold0001", AgentType.CURSOR)
    stopped_codex = FakeProcess("cold0002", AgentType.CODEX)
    stopped_terminal = FakeProcess("cold0003", AgentType.TERMINAL)
    stopped_remote = FakeProcess("cold0004", AgentType.CLAUDE, ExecutionTarget.REMOTE)
    manager.processes = {
        p.tab_id: cast(TTYDProcess, p)
        for p in (live, stopped_cursor, stopped_codex, stopped_terminal, stopped_remote)
    }

    async def fake_prune() -> list[str]:
        return []

    async def fake_session_exists(session_name: str) -> bool:
        return session_name == live.tmux_session

    monkeypatch.setattr(manager, "_prune_orphan_tmux_sessions", fake_prune)
    monkeypatch.setattr(manager, "_backfill_agent_session_ids", lambda: None)
    monkeypatch.setattr(manager, "_backfill_codex_session_ids", lambda: None)
    monkeypatch.setattr(manager, "_save_state", lambda: None)
    monkeypatch.setattr(ttyd_manager_module, "_ensure_tmux_server", lambda: None)
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", fake_session_exists)

    def unexpected_cold_scan():
        pytest.fail("hot reattach must not run the cold-launch ownership scan")

    monkeypatch.setattr(ttyd_manager_module, "_codex_scan_sessions", unexpected_cold_scan)
    monkeypatch.setattr(
        ttyd_manager_module.os,
        "popen",
        lambda command: SimpleNamespace(read=lambda: "one live managed session"),
    )

    _run_coro_in_isolated_thread(manager.start_all_tabs())

    assert started == ["live0001"]
    assert ensured == []
    assert live.is_active is True
    assert stopped_cursor.is_active is False
    assert stopped_codex.is_active is False
    assert stopped_terminal.is_active is False
    assert stopped_remote.is_active is False


def test_codex_backfill_uses_one_fresh_scan_per_startup(monkeypatch, tmp_path):
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    tabs = [
        SimpleNamespace(
            from_persisted_state=True,
            agent_type=AgentType.CODEX,
            target=ExecutionTarget.LOCAL,
            cwd=str(tmp_path),
            agent_session_id=f"sid-{i}",
            tab_id=str(i),
            name=str(i),
            tmux_session=f"tmux-{i}",
        )
        for i in range(32)
    ]
    manager.processes = {p.tab_id: p for p in tabs}
    scans = []
    entries = {
        p.agent_session_id: SimpleNamespace(cwd=str(tmp_path), ts=100, path="rollout") for p in tabs
    }

    def scan():
        scans.append(True)
        return entries

    monkeypatch.setattr(ttyd_manager_module, "_codex_scan_sessions", scan)
    manager._backfill_codex_session_ids()
    assert len(scans) == 1
    # The next startup must see a fresh snapshot, never a process-global cache.
    manager._backfill_codex_session_ids()
    assert len(scans) == 2


def test_codex_backfill_shared_scan_keeps_ambiguous_sessions_unpinned(monkeypatch, tmp_path):
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    tabs = [
        SimpleNamespace(
            from_persisted_state=True,
            agent_type=AgentType.CODEX,
            target=ExecutionTarget.LOCAL,
            cwd=str(tmp_path / name),
            agent_session_id=None,
            tab_id=name,
            name=name,
            tmux_session=name,
        )
        for name in ("unique", "ambiguous", "stopped")
    ]
    manager.processes = {p.tab_id: p for p in tabs}
    entries = {
        sid: SimpleNamespace(cwd=str(tmp_path / cwd), ts=100, path=str(tmp_path / f"rollout-{sid}"))
        for sid, cwd in (("u", "unique"), ("a", "ambiguous"), ("b", "ambiguous"), ("s", "stopped"))
    }
    for entry in entries.values():
        Path(entry.path).touch()
    monkeypatch.setattr(ttyd_manager_module, "_codex_scan_sessions", lambda: entries)
    monkeypatch.setattr(
        ttyd_manager_module,
        "_tmux_session_created",
        lambda name: None if name == "stopped" else 100,
    )
    monkeypatch.setattr(manager, "_save_state", lambda: None)
    manager._backfill_codex_session_ids()
    assert [p.agent_session_id for p in tabs] == ["u", None, None]


@pytest.mark.asyncio
async def test_cleanup_stops_ttyd_concurrently_and_preserves_every_tmux():
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    entered = set()
    all_entered = asyncio.Event()

    async def stop(tab_id, *, kill_tmux=False):
        assert kill_tmux is False
        entered.add(tab_id)
        if len(entered) == 8:
            all_entered.set()
        await asyncio.wait_for(all_entered.wait(), timeout=1)

    from functools import partial

    manager.processes = {
        str(i): SimpleNamespace(name=str(i), tmux_session=f"tmux-{i}", stop=partial(stop, i))
        for i in range(8)
    }
    await manager.cleanup()
    assert len(entered) == 8


def test_cold_restart_recovers_all_saved_non_codex_tabs(monkeypatch: MonkeyPatch) -> None:
    """With no surviving managed tmux, preserve full machine-restart recovery."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    started: list[str] = []
    ensured: list[str] = []

    class FakeProcess:
        def __init__(self, tab_id: str, agent_type: AgentType) -> None:
            self.tab_id = tab_id
            self.tmux_session = f"claude-hub-{tab_id}"
            self.agent_type = agent_type
            self.target = ExecutionTarget.LOCAL
            self.agent_session_id = None
            self.is_managed_chat = False
            self.resume_quarantined = False
            self.cwd = "/tmp"
            self.is_active = False
            self.archived = False
            self.archived_at = None

        async def start(self) -> None:
            started.append(self.tab_id)
            self.is_active = True

        async def ensure_tmux_session(self) -> bool:
            ensured.append(self.tab_id)
            return True

    claude = FakeProcess("cold1001", AgentType.CLAUDE)
    terminal = FakeProcess("cold1002", AgentType.TERMINAL)
    manager.processes = {p.tab_id: cast(TTYDProcess, p) for p in (claude, terminal)}

    async def fake_prune() -> list[str]:
        return []

    async def no_session_exists(session_name: str) -> bool:
        return False

    monkeypatch.setattr(manager, "_prune_orphan_tmux_sessions", fake_prune)
    monkeypatch.setattr(manager, "_backfill_agent_session_ids", lambda: None)
    monkeypatch.setattr(manager, "_backfill_codex_session_ids", lambda: None)
    monkeypatch.setattr(manager, "_save_state", lambda: None)
    monkeypatch.setattr(ttyd_manager_module, "_ensure_tmux_server", lambda: None)
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", no_session_exists)
    monkeypatch.setattr(ttyd_manager_module, "_codex_scan_sessions", lambda: {})
    monkeypatch.setattr(
        ttyd_manager_module.os,
        "popen",
        lambda command: SimpleNamespace(read=lambda: "no server running"),
    )

    _run_coro_in_isolated_thread(manager.start_all_tabs())

    assert sorted(started) == ["cold1001", "cold1002"]
    assert sorted(ensured) == ["cold1001", "cold1002"]
    assert claude.is_active is True
    assert terminal.is_active is True


@pytest.mark.asyncio
async def test_explicit_cursor_recovery_persists_rotated_sid_across_reload(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Opening a skipped Cursor tab must durably pin its constructive resume id."""
    state_file = tmp_path / "tabs.json"
    order_file = tmp_path / "order.json"
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", state_file)
    monkeypatch.setattr(ttyd_manager_module, "ORDER_FILE", order_file)
    monkeypatch.setattr(ttyd_manager_module, "_is_local_port_listening", lambda port: False)
    monkeypatch.setattr(ttyd_manager_module, "_cursor_id_exists", lambda sid, cwd: False)

    process = TTYDProcess(
        tab_id="cursor-explicit-recovery",
        port=12501,
        name="Stopped Cursor",
        cwd=str(tmp_path),
        agent_type=AgentType.CURSOR,
        agent_session_id="stale-cursor-sid",
        from_persisted_state=True,
    )
    process.is_active = False

    async def no_tmux(session_name: str) -> bool:
        return False

    async def fake_start() -> None:
        process._build_ttyd_command(session_exists=False)
        process.is_active = True

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", no_tmux)
    monkeypatch.setattr(process, "start", fake_start)

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {process.tab_id: process}
    manager._tab_order = [process.tab_id]
    manager._start_locks = {}

    tab = await manager.ensure_tab_running(process.tab_id)

    assert tab is not None
    assert tab.is_active is True
    assert tab.agent_session_id not in {None, "stale-cursor-sid"}
    assert document_exists(state_file)

    reloaded = TTYDManager()
    assert reloaded.processes[process.tab_id].agent_session_id == tab.agent_session_id


@pytest.mark.asyncio
async def test_explicit_codex_fallback_is_attributed_and_persisted_across_reload(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Opening a skipped Codex tab must commit the fallback rollout identity."""
    state_file = tmp_path / "tabs.json"
    order_file = tmp_path / "order.json"
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", state_file)
    monkeypatch.setattr(ttyd_manager_module, "ORDER_FILE", order_file)
    monkeypatch.setattr(ttyd_manager_module, "_is_local_port_listening", lambda port: False)
    monkeypatch.setattr(ttyd_manager_module, "_codex_scan_sessions", lambda: {})

    process = TTYDProcess(
        tab_id="codex-explicit-recovery",
        port=12502,
        name="Stopped Codex",
        cwd=str(tmp_path),
        agent_type=AgentType.CODEX,
        agent_session_id="stale-codex-sid",
        from_persisted_state=True,
    )
    process.is_active = False
    started: list[str] = []
    reconciled: list[list[str]] = []

    async def no_tmux(session_name: str) -> bool:
        return False

    async def fake_launch(tab: TTYDProcess) -> tuple[str, str]:
        assert tab is process
        tab.agent_session_id = "attributed-fallback-sid"
        tab._is_new_pin = True
        tab.resume_quarantined = False
        return "FALLBACK", "attributed-fallback-sid"

    async def fake_reconcile(tabs: list[TTYDProcess], pre_scan: dict) -> None:
        reconciled.append([tab.tab_id for tab in tabs])

    async def fake_start() -> None:
        started.append(process.tab_id)
        process.is_active = True

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", no_tmux)
    monkeypatch.setattr(process, "start", fake_start)

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {process.tab_id: process}
    manager._tab_order = [process.tab_id]
    manager._start_locks = {}
    monkeypatch.setattr(manager, "_launch_one_cold_codex_locked", fake_launch)
    monkeypatch.setattr(manager, "_reconcile_codex_phase_r", fake_reconcile)

    tab = await manager.ensure_tab_running(process.tab_id)

    assert tab is not None
    assert tab.is_active is True
    assert tab.agent_session_id == "attributed-fallback-sid"
    assert reconciled == [[process.tab_id]]
    assert started == [process.tab_id]

    reloaded = TTYDManager()
    restored = reloaded.processes[process.tab_id]
    assert restored.agent_session_id == "attributed-fallback-sid"
    assert restored.resume_quarantined is False


@pytest.mark.asyncio
async def test_explicit_prequarantined_codex_launch_failure_still_kills_writer(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An incoming quarantine flag must not suppress this attempt's rollback."""
    process = TTYDProcess(
        tab_id="prequarantined-codex",
        port=12503,
        name="Prequarantined Codex",
        cwd=str(tmp_path),
        agent_type=AgentType.CODEX,
        agent_session_id="untrusted-old-sid",
        from_persisted_state=True,
        resume_quarantined=True,
    )
    process.is_active = True
    stopped: list[bool] = []
    saves: list[str] = []

    async def no_tmux(_session_name: str) -> bool:
        return False

    async def fail_after_create(_tab: TTYDProcess) -> tuple[str, str]:
        process.is_active = True
        raise RuntimeError("launch failed after tmux create")

    async def fake_stop(kill_tmux: bool = False) -> None:
        stopped.append(kill_tmux)
        process.is_active = False

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", no_tmux)
    monkeypatch.setattr(ttyd_manager_module, "_codex_scan_sessions", lambda: {})
    monkeypatch.setattr(process, "stop", fake_stop)

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {process.tab_id: process}
    monkeypatch.setattr(manager, "_launch_one_cold_codex_locked", fail_after_create)
    monkeypatch.setattr(manager, "_save_state", lambda: saves.append("saved"))

    with pytest.raises(RuntimeError, match="launch failed after tmux create"):
        await manager._start_missing_tab_identity_safe(process)

    assert stopped == [True]
    assert process.is_active is False
    assert process.resume_quarantined is True
    assert process.agent_session_id is None
    assert saves == ["saved"]


@pytest.mark.asyncio
async def test_explicit_codex_recovery_cancellation_shields_writer_teardown(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Cancellation after tmux creation must wait for kill and durable quarantine."""
    process = TTYDProcess(
        tab_id="cancelled-codex-recovery",
        port=12504,
        name="Cancelled Codex",
        cwd=str(tmp_path),
        agent_type=AgentType.CODEX,
        agent_session_id="old-codex-sid",
        from_persisted_state=True,
    )
    process.is_active = False
    launch_created = asyncio.Event()
    keep_launch_open = asyncio.Event()
    stopped: list[bool] = []
    saves: list[str] = []

    async def no_tmux(_session_name: str) -> bool:
        return False

    async def wait_after_create(_tab: TTYDProcess) -> tuple[str, str]:
        process.is_active = True
        launch_created.set()
        await keep_launch_open.wait()
        raise AssertionError("cancelled launch should not resume")

    async def fake_stop(kill_tmux: bool = False) -> None:
        await asyncio.sleep(0)
        stopped.append(kill_tmux)
        process.is_active = False

    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", no_tmux)
    monkeypatch.setattr(ttyd_manager_module, "_codex_scan_sessions", lambda: {})
    monkeypatch.setattr(process, "stop", fake_stop)

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {process.tab_id: process}
    monkeypatch.setattr(manager, "_launch_one_cold_codex_locked", wait_after_create)
    monkeypatch.setattr(manager, "_save_state", lambda: saves.append("saved"))

    recovery = asyncio.create_task(manager._start_missing_tab_identity_safe(process))
    await launch_created.wait()
    recovery.cancel()

    with pytest.raises(asyncio.CancelledError):
        await recovery

    assert stopped == [True]
    assert process.is_active is False
    assert process.resume_quarantined is True
    assert process.agent_session_id is None
    assert saves == ["saved"]


@pytest.mark.asyncio
async def test_explicit_codex_cleanup_failure_persists_quarantine_evidence(
    monkeypatch: MonkeyPatch,
) -> None:
    """Repeated tmux kill failure must still durably retain its owner evidence."""
    process = TTYDProcess(
        tab_id="codex-cleanup-failure",
        port=12505,
        name="Codex Cleanup Failure",
        agent_type=AgentType.CODEX,
        agent_session_id="last-known-owner-sid",
        from_persisted_state=True,
    )
    stop_attempts: list[bool] = []
    saved: list[tuple[str | None, bool, str | None]] = []

    async def failed_stop(kill_tmux: bool = False) -> None:
        stop_attempts.append(kill_tmux)
        raise RuntimeError("tmux still alive")

    monkeypatch.setattr(process, "stop", failed_stop)

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {process.tab_id: process}
    monkeypatch.setattr(
        manager,
        "_save_state",
        lambda: saved.append(
            (
                process.agent_session_id,
                process.resume_quarantined,
                process._pending_quarantine_reason,
            )
        ),
    )

    with pytest.raises(RuntimeError, match="failed to stop owned tmux/ttyd"):
        await manager._finish_explicit_codex_recovery_rollback(process, "test rollback")

    assert stop_attempts == [True, True]
    assert process.agent_session_id == "last-known-owner-sid"
    assert process.resume_quarantined is True
    assert "cleanup failed" in (process._pending_quarantine_reason or "")
    assert saved == [
        (
            "last-known-owner-sid",
            True,
            process._pending_quarantine_reason,
        )
    ]


def test_quarantine_preserves_sid_when_teardown_cannot_be_proven(
    monkeypatch: MonkeyPatch,
) -> None:
    """Do not erase the last owner SID when its process may still be writing."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    tab = TTYDProcess(
        tab_id="tab-live-writer",
        port=12407,
        name="Live Writer",
        agent_type=AgentType.CODEX,
        agent_session_id="owned-sid",
    )

    async def _failed_stop(*, kill_tmux: bool = False) -> None:
        assert kill_tmux is True
        raise RuntimeError("tmux survived")

    monkeypatch.setattr(tab, "stop", _failed_stop)

    async def _exercise() -> None:
        with pytest.raises(RuntimeError, match="failed to stop owned tmux/ttyd"):
            await manager._quarantine_codex_tab(tab, "ambiguous attribution")

    _run_coro_in_isolated_thread(_exercise())

    assert tab.agent_session_id == "owned-sid"
    assert tab.resume_quarantined is True
    assert "cleanup failed" in (tab._pending_quarantine_reason or "")


def test_legacy_state_without_shell_explicitly_provided_uses_agent_cli(
    monkeypatch: MonkeyPatch, tmp_path
) -> None:
    """Legacy tabs.json (no shell_explicitly_provided key) must not bypass the
    agent CLI/resume path for Claude/Codex/Cursor tabs.

    Before the fix, the fallback ``bool(shell)`` was always True because
    ``self.shell`` is always non-None, so every agent tab was treated as an
    explicit-shell tab and launched the shell directly instead of the agent
    CLI with resume/session-id semantics.
    """
    state_file = tmp_path / "tabs.json"
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", state_file)

    # Build persisted rows the way a pre-shell_explicitly_provided backend
    # would have: include "shell" but omit "shell_explicitly_provided".
    def _legacy_row(tab_id: str, agent_type: AgentType, shell: str) -> dict:
        proc = TTYDProcess(
            tab_id=tab_id,
            port=12380 + hash(tab_id) % 100,
            name=tab_id,
            agent_type=agent_type,
            shell=shell,
        )
        row = proc.to_dict()
        row.pop("shell_explicitly_provided", None)
        return row

    rows = [
        # Agent tabs whose shell equals the default agent command: these must
        # NOT be treated as explicit-shell overrides.
        _legacy_row("legacy-claude", AgentType.CLAUDE, "claude"),
        _legacy_row("legacy-codex", AgentType.CODEX, "codex"),
        _legacy_row("legacy-cursor", AgentType.CURSOR, "agent"),
        # A terminal tab: flag has no behavioral effect but must default False.
        _legacy_row("legacy-terminal", AgentType.TERMINAL, "/bin/zsh"),
        # An agent tab whose shell differs from the agent command: this WAS an
        # explicit override and must keep running the shell directly.
        _legacy_row("legacy-claude-override", AgentType.CLAUDE, "/bin/bash"),
    ]
    write_document(state_file, rows)

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager.processes = {}
    manager._next_port = 10000
    manager._load_state()

    # Claude/Codex/Cursor with default agent command shell: NOT explicit, so
    # they must use the agent CLI/resume path (not the shell-direct branch).
    for tab_id, agent_type in [
        ("legacy-claude", AgentType.CLAUDE),
        ("legacy-codex", AgentType.CODEX),
        ("legacy-cursor", AgentType.CURSOR),
    ]:
        proc = manager.processes[tab_id]
        assert (
            proc._shell_explicitly_provided is False
        ), f"{tab_id}: default agent shell must not be marked explicit"
        cmd = proc._build_ttyd_command(session_exists=False)
        # The explicit-shell branch appends self.shell directly; the agent CLI
        # branch wraps the agent command with resume/session flags. For a fresh
        # (non-recover) launch the tail must contain the agent command, not a
        # bare shell path.
        tail = cmd[-1]
        agent_cmd = ttyd_manager_module.get_agent_command(agent_type)
        assert agent_cmd in tail, f"{tab_id}: agent CLI path must be used"

    # Terminal tab defaults to non-explicit (no behavioral difference).
    term = manager.processes["legacy-terminal"]
    assert term._shell_explicitly_provided is False

    # Agent tab with a non-default shell WAS an explicit override: keep it.
    override = manager.processes["legacy-claude-override"]
    assert override._shell_explicitly_provided is True
    cmd = override._build_ttyd_command(session_exists=False)
    assert "/bin/bash" in cmd[-1]

    # The next save must persist the now-derived key deterministically.
    # Exercise the real manager save boundary (not just to_dict()) and verify
    # the persisted raw JSON contains the expected boolean for every row.
    manager._save_state()
    saved_rows = read_document(state_file)["tabs"]
    saved_by_id = {row["id"]: row for row in saved_rows}

    expected_explicit = {
        "legacy-claude": False,
        "legacy-codex": False,
        "legacy-cursor": False,
        "legacy-terminal": False,
        "legacy-claude-override": True,
    }
    for tab_id, expected in expected_explicit.items():
        row = saved_by_id[tab_id]
        assert (
            "shell_explicitly_provided" in row
        ), f"{tab_id}: saved row must include shell_explicitly_provided"
        assert row["shell_explicitly_provided"] is expected, (
            f"{tab_id}: expected shell_explicitly_provided={expected}, "
            f"got {row['shell_explicitly_provided']}"
        )

    # Reload from the persisted (migrated) state to prove the representation
    # is stable: the boolean round-trips unchanged through save+load.
    manager2 = TTYDManager.__new__(TTYDManager)
    manager2._maso_archive_source = None
    manager2.processes = {}
    manager2._next_port = 10000
    manager2._load_state()
    for tab_id, expected in expected_explicit.items():
        proc = manager2.processes[tab_id]
        assert (
            proc._shell_explicitly_provided is expected
        ), f"{tab_id}: stable reload must preserve shell_explicitly_provided={expected}"


@pytest.mark.asyncio
async def test_fork_tab_copies_history_up_to_ordinal(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    # ``import ... as workspace_manager`` would resolve to the singleton
    # instance (the services package rebinds that name); importlib returns the
    # module object so monkeypatching STATE_ROOT sticks for the store.
    wm_module = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_module, "STATE_ROOT", tmp_path / "state")

    from claude_hub.models import AgentStreamEvent, AgentStreamEventType
    from claude_hub.services.agent_stream.store import AgentStreamStore

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12020
    manager.processes = {}
    manager._tab_order = []

    async def fake_start(self: TTYDProcess) -> None:
        return None

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return False

    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)

    source = await manager.create_tab(
        name="Source",
        shell="/bin/zsh",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )

    def make_event(turn_id: str, text: str) -> AgentStreamEvent:
        return AgentStreamEvent(
            stream_sequence=0,
            session_id=f"terminal-tab-{source.id}",
            tab_id=source.id,
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_STARTED,
            turn_id=turn_id,
            payload={"summary": text},
            created_at=datetime.now(timezone.utc),
        )

    store = AgentStreamStore("terminal-tabs", f"terminal-tab-{source.id}")
    await store.append(make_event("turn-a", "first message"))
    await store.append(make_event("turn-b", "second message"))

    # Fork from turn 0 (inclusive): only the first turn is copied.
    forked = await manager.fork_tab(source.id, 0)
    assert forked is not None
    assert forked.forked_from_tab_id == source.id
    assert forked.forked_from_ordinal == 0

    forked_store = AgentStreamStore("terminal-tabs", f"terminal-tab-{forked.id}")
    page = await forked_store.read_since(-1, limit=100)
    assert len(page.events) == 1
    assert page.events[0].turn_id == "turn-a"
    assert page.events[0].tab_id == forked.id

    # A client that hydrated only the newest slice of a long conversation
    # cannot compute a conversation-wide ordinal, so it names the turn instead.
    named = await manager.fork_tab(source.id, 0, "turn-b")
    assert named is not None
    assert named.forked_from_ordinal == 1
    named_page = await AgentStreamStore("terminal-tabs", f"terminal-tab-{named.id}").read_since(
        -1, limit=100
    )
    assert [event.turn_id for event in named_page.events] == ["turn-a", "turn-b"]
    with pytest.raises(ValueError):
        await manager.fork_tab(source.id, 0, "turn-missing")

    # Out-of-range ordinal raises ValueError; missing source returns None.
    with pytest.raises(ValueError):
        await manager.fork_tab(source.id, 99)
    assert await manager.fork_tab("nonexistent-tab", 0) is None


@pytest.mark.asyncio
async def test_duplicate_and_fork_of_subagent_tab_are_ordinary_chats(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A copied subagent Chat must not inherit its subagent identity (env or link)."""
    wm_module = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_module, "STATE_ROOT", tmp_path / "state")

    from claude_hub.models import AgentStreamEvent, AgentStreamEventType
    from claude_hub.services.agent_stream.store import AgentStreamStore

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12040
    manager.processes = {}
    manager._tab_order = []

    async def fake_start(self: TTYDProcess) -> None:
        return None

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return False

    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)

    parent = await manager.create_tab(
        name="Parent", cwd=str(tmp_path), agent_type=AgentType.CODEX, session_kind=SessionKind.CHAT
    )
    source = await manager.create_tab(
        name="Sub",
        cwd=str(tmp_path),
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        env={"CLAUDE_HUB_SUBAGENT_ID": "sa-1", "KEEP_ME": "1"},
        parent_tab_id=parent.id,
        subagent_id="sa-1",
    )
    await AgentStreamStore("terminal-tabs", f"terminal-tab-{source.id}").append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id=f"terminal-tab-{source.id}",
            tab_id=source.id,
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_STARTED,
            turn_id="turn-a",
            payload={"summary": "hi"},
            created_at=datetime.now(timezone.utc),
        )
    )
    copies = [await manager.duplicate_tab(source.id), await manager.fork_tab(source.id, 0)]
    for copy in copies:
        assert copy is not None
        assert copy.subagent_id is None and copy.parent_tab_id is None
        assert "CLAUDE_HUB_SUBAGENT_ID" not in copy.env
        assert copy.env.get("KEEP_ME") == "1"
    original = manager.get_tab(source.id)
    assert original is not None and original.env["CLAUDE_HUB_SUBAGENT_ID"] == "sa-1"


async def test_compute_tab_unread_flags_completed_turn(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    # Same setup as the fork tests: a bare manager with a real tab and an event
    # stream, so compute_tab_unread runs against real data (no monkeypatched
    # store) and the timezone/import bugs would surface here.
    wm_module = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_module, "STATE_ROOT", tmp_path / "state")

    from claude_hub.models import AgentStreamEvent, AgentStreamEventType
    from claude_hub.services.agent_stream.store import AgentStreamStore

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 12020
    manager.processes = {}
    manager._tab_order = []

    async def fake_start(self: TTYDProcess) -> None:
        return None

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return False

    def fake_save_state() -> None:
        return None

    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(manager, "_save_state", fake_save_state)

    tab = await manager.create_tab(
        name="Source",
        shell="/bin/zsh",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    process = manager.processes[tab.id]

    # No completed turn yet → not unread.
    assert await manager.compute_tab_unread(process) is False

    def make_event(event_type: AgentStreamEventType) -> AgentStreamEvent:
        return AgentStreamEvent(
            stream_sequence=0,
            session_id=f"terminal-tab-{tab.id}",
            tab_id=tab.id,
            agent_type=AgentType.CLAUDE,
            type=event_type,
            turn_id="turn-a",
            payload={"status": "completed"},
            created_at=datetime.now(timezone.utc),
        )

    store = AgentStreamStore("terminal-tabs", f"terminal-tab-{tab.id}")
    await store.append(make_event(AgentStreamEventType.TURN_COMPLETED))

    # A completed turn that was never viewed → unread.
    assert await manager.compute_tab_unread(process) is True

    # Mark viewed → no longer unread.
    assert manager.mark_tab_viewed(tab.id) is True
    assert await manager.compute_tab_unread(process) is False


def _make_fork_test_manager(
    monkeypatch: MonkeyPatch, tmp_path: Path, start_port: int
) -> TTYDManager:
    """Build a TTYDManager with a stubbed process lifecycle for fork tests.

    ``start``, ``ensure_tmux_session``, and ``stop`` are stubbed so no real
    ttyd/tmux process is spawned. ``stop`` is stubbed (in addition to the
    existing fork test's stubs) because the orphan-cleanup path calls
    ``delete_tab`` -> ``process.stop(kill_tmux=True)``, which must complete
    for the tab to be removed.
    """
    wm_module = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_module, "STATE_ROOT", tmp_path / "state")

    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._start_locks = {}
    manager._next_port = start_port
    manager.processes = {}
    manager._tab_order = []

    async def fake_start(self: TTYDProcess) -> None:
        return None

    async def fake_ensure_tmux_session(self: TTYDProcess) -> bool:
        return False

    async def fake_stop(self: TTYDProcess, kill_tmux: bool = False) -> None:
        return None

    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", fake_ensure_tmux_session)
    monkeypatch.setattr(TTYDProcess, "stop", fake_stop)
    return manager


def _make_turn_event(source_id: str, turn_id: str, seq: int) -> AgentStreamEvent:
    from claude_hub.models import AgentStreamEventType

    return AgentStreamEvent(
        stream_sequence=0,
        session_id=f"terminal-tab-{source_id}",
        tab_id=source_id,
        agent_type=AgentType.CLAUDE,
        type=AgentStreamEventType.TURN_STARTED,
        turn_id=turn_id,
        payload={"summary": f"event-{seq}"},
        created_at=datetime.now(timezone.utc),
    )


def test_event_turn_ordinals_prefix_by_first_appearance() -> None:
    """``_event_turn_ordinals`` assigns ordinals by first appearance of turn_id."""
    from claude_hub.models import AgentStreamEvent, AgentStreamEventType

    def make_event(turn_id) -> AgentStreamEvent:
        return AgentStreamEvent(
            stream_sequence=0,
            session_id="s",
            tab_id="t",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_STARTED,
            turn_id=turn_id,
            payload={},
            created_at=datetime.now(timezone.utc),
        )

    # [A, B, A] -> [0, 1, 0]: interleaving does not create a new ordinal.
    assert _event_turn_ordinals([make_event("A"), make_event("B"), make_event("A")]) == [
        0,
        1,
        0,
    ]
    # Legacy events (no turn_id) fold into the currently open turn.
    assert _event_turn_ordinals([make_event("A"), make_event(None), make_event("B")]) == [
        0,
        0,
        1,
    ]
    # A leading legacy event opens turn 0 rather than breaking the prefix.
    assert _event_turn_ordinals([make_event(None), make_event("A")]) == [0, 0]


@pytest.mark.asyncio
async def test_fork_tab_rejected_when_fork_cap_reached(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Forking is rejected once the per-source-tab cap is reached."""
    from claude_hub.config import settings
    from claude_hub.services.agent_stream.store import AgentStreamStore

    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13000)
    source = await manager.create_tab(
        name="Source",
        shell="/bin/zsh",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    store = AgentStreamStore("terminal-tabs", f"terminal-tab-{source.id}")
    await store.append(_make_turn_event(source.id, "turn-a", 0))
    await store.append(_make_turn_event(source.id, "turn-b", 1))

    cap = settings.max_forks_per_tab
    for _ in range(cap):
        forked = await manager.fork_tab(source.id, 0)
        assert forked is not None

    # The next fork exceeds the per-source cap.
    with pytest.raises(TabLimitExceededError):
        await manager.fork_tab(source.id, 0)

    # Exactly ``cap`` forks exist and the source is untouched.
    assert manager._count_forks(source.id) == cap
    assert manager.get_tab(source.id) is not None


@pytest.mark.asyncio
async def test_create_tab_limit_counts_only_live_tabs(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Archived tabs hold no runtime, so they do not block new live tabs."""
    from claude_hub.config import settings

    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13050)
    monkeypatch.setattr(settings, "max_total_tabs", 2)
    for index in range(3):
        archived = await manager.create_tab(
            name=f"Archived {index}",
            shell="/bin/zsh",
            cwd=str(tmp_path),
            session_kind=SessionKind.CHAT,
        )
        manager.processes[archived.id].archived = True

    for index in range(2):
        assert await manager.create_tab(
            name=f"Live {index}",
            shell="/bin/zsh",
            cwd=str(tmp_path),
            session_kind=SessionKind.CHAT,
        )

    with pytest.raises(TabLimitExceededError, match="live tab limit reached"):
        await manager.create_tab(
            name="Over limit",
            shell="/bin/zsh",
            cwd=str(tmp_path),
            session_kind=SessionKind.CHAT,
        )
    assert len(manager.processes) == 5


@pytest.mark.asyncio
async def test_fork_tab_cleans_up_orphan_on_replace_all_failure(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A replace_all failure deletes the just-created tab, leaving no orphan."""
    from claude_hub.services.agent_stream.store import AgentStreamStore

    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13100)
    source = await manager.create_tab(
        name="Source",
        shell="/bin/zsh",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    store = AgentStreamStore("terminal-tabs", f"terminal-tab-{source.id}")
    await store.append(_make_turn_event(source.id, "turn-a", 0))

    async def boom(self: AgentStreamStore, events) -> None:
        raise RuntimeError("replace_all failed")

    monkeypatch.setattr(AgentStreamStore, "replace_all", boom)

    tabs_before = set(manager.processes)
    with pytest.raises(RuntimeError):
        await manager.fork_tab(source.id, 0)

    # No orphan tab: the just-created fork was deleted; the source remains.
    assert set(manager.processes) == tabs_before
    assert manager.get_tab(source.id) is not None


@pytest.mark.asyncio
async def test_fork_tab_interleaved_turns_keeps_complete_turns(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Fork at ordinal 1 of interleaved [A,B,A] includes all three events."""
    from claude_hub.services.agent_stream.store import AgentStreamStore

    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13200)
    source = await manager.create_tab(
        name="Source",
        shell="/bin/zsh",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    store = AgentStreamStore("terminal-tabs", f"terminal-tab-{source.id}")
    # Interleaved turns: A, B, A.
    await store.append(_make_turn_event(source.id, "turn-a", 0))
    await store.append(_make_turn_event(source.id, "turn-b", 1))
    await store.append(_make_turn_event(source.id, "turn-a", 2))

    # Fork at ordinal 1 (turn B): both complete turns are included.
    forked = await manager.fork_tab(source.id, 1)
    assert forked is not None

    forked_store = AgentStreamStore("terminal-tabs", f"terminal-tab-{forked.id}")
    page = await forked_store.read_since(-1, limit=100)
    assert len(page.events) == 3
    assert [ev.turn_id for ev in page.events] == ["turn-a", "turn-b", "turn-a"]


@pytest.mark.asyncio
async def test_fork_tab_at_middle_ordinal_keeps_prefix(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Fork at ordinal 0 of interleaved [A,B,A,C] keeps only A's events."""
    from claude_hub.services.agent_stream.store import AgentStreamStore

    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13300)
    source = await manager.create_tab(
        name="Source",
        shell="/bin/zsh",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    store = AgentStreamStore("terminal-tabs", f"terminal-tab-{source.id}")
    # Interleaved turns: A, B, A, C.
    await store.append(_make_turn_event(source.id, "turn-a", 0))
    await store.append(_make_turn_event(source.id, "turn-b", 1))
    await store.append(_make_turn_event(source.id, "turn-a", 2))
    await store.append(_make_turn_event(source.id, "turn-c", 3))

    # Fork at ordinal 0 (turn A): only A's events (0 and 2) are included.
    forked = await manager.fork_tab(source.id, 0)
    assert forked is not None

    forked_store = AgentStreamStore("terminal-tabs", f"terminal-tab-{forked.id}")
    page = await forked_store.read_since(-1, limit=100)
    assert len(page.events) == 2
    assert [ev.turn_id for ev in page.events] == ["turn-a", "turn-a"]
    assert [ev.payload["summary"] for ev in page.events] == ["event-0", "event-2"]


def _make_archive_test_manager(
    monkeypatch: MonkeyPatch, tmp_path: Path, *, archived: bool = False
) -> tuple[TTYDManager, TTYDProcess]:
    """Bare manager + one real chat process, with state file isolated."""
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 14000
    manager.processes = {}
    manager._tab_order = []
    manager._start_locks = {}

    process = TTYDProcess(
        tab_id="archive-tab",
        port=14001,
        name="To Archive",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        archived=archived,
    )
    manager.processes[process.tab_id] = process
    manager._tab_order.append(process.tab_id)

    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", tmp_path / "tabs.json")
    return manager, process


@pytest.mark.asyncio
async def test_archive_tab_marks_flag_and_releases_resources(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    manager, process = _make_archive_test_manager(monkeypatch, tmp_path)

    stopped: list[bool] = []
    stream_stopped: list[str] = []

    async def fake_stop(self: TTYDProcess, kill_tmux: bool = False) -> None:
        stopped.append(kill_tmux)

    async def fake_stop_session_stream(session_id: str) -> None:
        stream_stopped.append(session_id)

    monkeypatch.setattr(TTYDProcess, "stop", fake_stop)
    monkeypatch.setattr(
        "claude_hub.services.agent_stream.tailer.stop_session_stream",
        fake_stop_session_stream,
    )

    result = await manager.archive_tab("archive-tab")

    assert result is not None
    assert result.archived is True
    assert result.archived_at is not None
    assert process.archived is True
    assert process.archived_at is not None
    assert stopped == [True]  # kill_tmux=True releases tmux
    assert stream_stopped == ["terminal-tab-archive-tab"]
    assert process.is_active is False


@pytest.mark.asyncio
async def test_archive_tab_returns_none_for_missing(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    manager, _ = _make_archive_test_manager(monkeypatch, tmp_path)

    result = await manager.archive_tab("missing-tab")

    assert result is None


@pytest.mark.asyncio
async def test_unarchive_tab_clears_flag(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    manager, process = _make_archive_test_manager(monkeypatch, tmp_path, archived=True)
    process.archived_at = datetime.now()

    async def fake_ensure_tab_running(self: TTYDManager, tab_id: str) -> None:
        return None

    monkeypatch.setattr(TTYDManager, "ensure_tab_running", fake_ensure_tab_running)

    result = await manager.unarchive_tab("archive-tab")

    assert result is not None
    assert result.archived is False
    assert result.archived_at is None
    assert process.archived is False
    assert process.archived_at is None


@pytest.mark.asyncio
async def test_unarchive_tab_rejected_at_live_tab_limit(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from claude_hub.config import settings

    manager, process = _make_archive_test_manager(monkeypatch, tmp_path, archived=True)
    process.archived_at = datetime.now()
    live = TTYDProcess(
        tab_id="live-tab",
        port=14002,
        name="Live",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    manager.processes[live.tab_id] = live
    monkeypatch.setattr(settings, "max_total_tabs", 1)

    async def fail_ensure_tab_running(self: TTYDManager, tab_id: str) -> None:
        raise AssertionError("a rejected unarchive must not start the runtime")

    monkeypatch.setattr(TTYDManager, "ensure_tab_running", fail_ensure_tab_running)

    with pytest.raises(TabLimitExceededError, match="live tab limit reached"):
        await manager.unarchive_tab("archive-tab")

    assert process.archived is True
    assert process.archived_at is not None


@pytest.mark.asyncio
async def test_unarchive_tab_returns_none_for_missing(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    manager, _ = _make_archive_test_manager(monkeypatch, tmp_path)

    result = await manager.unarchive_tab("missing-tab")

    assert result is None


def test_list_tabs_excludes_archived(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    manager, _ = _make_archive_test_manager(monkeypatch, tmp_path)
    archived = TTYDProcess(
        tab_id="archived-tab",
        port=14002,
        name="Archived One",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        archived=True,
        archived_at=datetime.now(),
    )
    manager.processes[archived.tab_id] = archived
    manager._tab_order.append(archived.tab_id)

    assert [t.id for t in manager.list_tabs()] == ["archive-tab"]
    assert [t.id for t in manager.list_archived_tabs()] == ["archived-tab"]


def test_list_tabs_does_not_emit_full_state_at_info(
    caplog: pytest.LogCaptureFixture, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    manager, _ = _make_archive_test_manager(monkeypatch, tmp_path)

    with caplog.at_level(logging.INFO, logger=ttyd_manager_module.__name__):
        assert [tab.id for tab in manager.list_tabs()] == ["archive-tab"]

    assert not [record for record in caplog.records if record.name == ttyd_manager_module.__name__]


def test_list_archived_tabs_sorted_newest_first(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 14100
    manager.processes = {}
    manager._tab_order = []
    manager._start_locks = {}

    older = TTYDProcess(
        tab_id="older-tab",
        port=14101,
        name="Older",
        agent_type=AgentType.CLAUDE,
        archived=True,
        archived_at=datetime.now() - timedelta(days=2),
    )
    newer = TTYDProcess(
        tab_id="newer-tab",
        port=14102,
        name="Newer",
        agent_type=AgentType.CLAUDE,
        archived=True,
        archived_at=datetime.now(),
    )
    manager.processes[older.tab_id] = older
    manager.processes[newer.tab_id] = newer

    assert [t.id for t in manager.list_archived_tabs()] == ["newer-tab", "older-tab"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_operation", ["delete", "ensure"])
async def test_delete_and_listener_recovery_share_tab_lifecycle_lock(
    monkeypatch: MonkeyPatch,
    first_operation: str,
) -> None:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._start_locks = {}
    process = TTYDProcess(
        tab_id="delete-reconnect-race",
        port=12358,
        name="Delete reconnect race",
        agent_type=AgentType.TERMINAL,
    )
    manager.processes = {process.tab_id: process}
    manager._tab_order = [process.tab_id]
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    second_entered = asyncio.Event()
    listener = {"alive": first_operation == "delete"}
    starts: list[str] = []
    stops: list[str] = []
    saved_states: list[list[str]] = []
    discards: list[tuple[str, str]] = []

    async def fake_start(record: TTYDProcess) -> None:
        assert record is process
        starts.append(record.tab_id)
        if first_operation == "ensure":
            first_entered.set()
            await release_first.wait()
        listener["alive"] = True
        process.is_active = True

    async def fake_stop(*, kill_tmux: bool = False) -> None:
        assert kill_tmux is True
        stops.append(process.tab_id)
        listener["alive"] = False
        process.is_active = False
        if first_operation == "delete":
            first_entered.set()
            await release_first.wait()

    async def fake_discard(workspace_id: str, session_id: str) -> None:
        assert process.tab_id not in manager.processes
        assert not manager._start_locks[process.tab_id].locked()
        discards.append((workspace_id, session_id))

    monkeypatch.setattr(process, "stop", fake_stop)
    monkeypatch.setattr(manager, "_start_missing_tab_identity_safe", fake_start)
    monkeypatch.setattr(
        ttyd_manager_module, "_is_local_port_listening", lambda _port: listener["alive"]
    )
    monkeypatch.setattr(manager, "_save_order", lambda: None)
    monkeypatch.setattr(
        manager, "_persist_state", lambda: saved_states.append(list(manager.processes))
    )
    stream_module = importlib.import_module("claude_hub.services.agent_stream.tailer")
    monkeypatch.setattr(stream_module, "discard_retired_session_artifacts", fake_discard)

    async def run_operation(operation: str, *, second: bool = False) -> object:
        if second:
            second_entered.set()
        if operation == "delete":
            return await manager.delete_tab(process.tab_id)
        return await manager.ensure_tab_running(process.tab_id)

    tasks: list[asyncio.Task[object]] = []
    try:
        first = asyncio.create_task(run_operation(first_operation))
        tasks.append(first)
        await asyncio.wait_for(first_entered.wait(), timeout=2.0)
        other = "ensure" if first_operation == "delete" else "delete"
        second = asyncio.create_task(run_operation(other, second=True))
        tasks.append(second)
        await asyncio.wait_for(second_entered.wait(), timeout=2.0)
        if first_operation == "delete":
            assert starts == [], "reconnect started a listener during deletion"
        else:
            assert stops == [], "deletion overtook an in-progress listener start"
        assert not second.done()
        release_first.set()
        _, pending = await asyncio.wait(tasks, timeout=2.0)
        assert not pending
        results = {first_operation: first.result(), other: second.result()}
        assert results["delete"] is True
        if first_operation == "delete":
            assert results["ensure"] is None
            assert starts == []
        else:
            assert isinstance(results["ensure"], TerminalTab)
            assert starts == [process.tab_id]
        assert stops == [process.tab_id]
        assert listener["alive"] is False
        assert manager.processes == {} and manager._tab_order == []
        assert saved_states and saved_states[-1] == []
        assert discards == [("terminal-tabs", f"terminal-tab-{process.tab_id}")]
    finally:
        release_first.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=2.0)
            for task in tasks:
                if task.done() and not task.cancelled():
                    task.exception()
            assert not pending, "test-owned lifecycle operations did not finish"


def _make_lifecycle_subject(
    monkeypatch: MonkeyPatch,
) -> tuple[TTYDManager, TTYDProcess, list[str]]:
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    process = TTYDProcess(
        tab_id="lifecycle-current-tab", port=12359, name="Lifecycle", agent_type=AgentType.TERMINAL
    )
    manager.processes = {process.tab_id: process}
    manager._tab_order = [process.tab_id]
    manager._start_locks = {process.tab_id: asyncio.Lock()}
    manager._status_cache = {}
    calls: list[str] = []

    async def start() -> None:
        calls.append("start")
        process.is_active = True

    async def stop(*, kill_tmux: bool = False) -> None:
        calls.append("stop")
        process.is_active = False

    async def ensure_tmux() -> bool:
        calls.append("tmux")
        return True

    async def switch(env: dict[str, str], solo_mode: bool | None = None) -> None:
        calls.append("switch")
        process.env = dict(env)

    async def start_missing(current: TTYDProcess) -> None:
        assert current is process
        await current.start()

    async def discard(_workspace_id: str, _session_id: str) -> None:
        pass

    async def fence_stream(session_id: str) -> bool:
        # This subject tests queued tab-lock writers, not structured runtime
        # retirement. Unrelated managers must not add pre-lock scheduling here.
        assert session_id == f"terminal-tab-{process.tab_id}"
        return False

    async def stop_stream(_session_id: str) -> None:
        pass

    monkeypatch.setattr(process, "start", start)
    monkeypatch.setattr(process, "stop", stop)
    monkeypatch.setattr(process, "ensure_tmux_session", ensure_tmux)
    monkeypatch.setattr(process, "switch_env", switch)
    monkeypatch.setattr(manager, "_start_missing_tab_identity_safe", start_missing)
    monkeypatch.setattr(manager, "_schedule_codex_discovery", lambda _process: None)
    monkeypatch.setattr(manager, "_save_state", lambda: None)
    monkeypatch.setattr(manager, "_persist_state", lambda: None)
    monkeypatch.setattr(manager, "_save_order", lambda: None)
    monkeypatch.setattr(ttyd_manager_module, "_is_local_port_listening", lambda _port: False)
    stream = importlib.import_module("claude_hub.services.agent_stream.tailer")
    monkeypatch.setattr(stream, "discard_retired_session_artifacts", discard)
    monkeypatch.setattr(stream, "fence_session_stream", fence_stream)
    monkeypatch.setattr(stream, "stop_session_stream", stop_stream)
    return manager, process, calls


async def _lifecycle_call(
    manager: TTYDManager, tab_id: str, operation: str, entered: asyncio.Event | None = None
) -> object:
    if entered is not None:
        entered.set()
    if operation == "delete":
        return await manager.delete_tab(tab_id)
    if operation == "archive":
        return await manager.archive_tab(tab_id)
    if operation == "unarchive":
        return await manager.unarchive_tab(tab_id)
    if operation == "ensure":
        return await manager.ensure_tab_running(tab_id)
    if operation == "tmux":
        return await manager.ensure_tab_tmux_session(tab_id)
    if operation == "update":
        return await manager.update_tab(tab_id, shell="changed-shell")
    if operation == "switch":
        return await manager.switch_env(tab_id, {"TEST_LIFECYCLE": "changed"})
    raise AssertionError(f"unexpected test operation: {operation}")


async def _finish_lifecycle_calls(tasks: list[asyncio.Task[object]]) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=2.0)
        for task in tasks:
            if task.done() and not task.cancelled():
                task.exception()
        assert not pending, "test-owned lifecycle operation did not finish"


@pytest.mark.asyncio
async def test_queued_ensure_rechecks_archive_after_acquiring_lock(
    monkeypatch: MonkeyPatch,
) -> None:
    manager, process, calls = _make_lifecycle_subject(monkeypatch)
    archive_entered, ensure_entered = asyncio.Event(), asyncio.Event()
    tasks: list[asyncio.Task[object]] = []
    try:
        async with manager._start_locks[process.tab_id]:
            archive = asyncio.create_task(
                _lifecycle_call(manager, process.tab_id, "archive", archive_entered)
            )
            tasks.append(archive)
            await asyncio.wait_for(archive_entered.wait(), timeout=2.0)
            assert not process.archived, "archive changed state outside the lifecycle lock"
            ensure = asyncio.create_task(
                _lifecycle_call(manager, process.tab_id, "ensure", ensure_entered)
            )
            tasks.append(ensure)
            await asyncio.wait_for(ensure_entered.wait(), timeout=2.0)
            assert not ensure.done()
        _, pending = await asyncio.wait(tasks, timeout=2.0)
        assert not pending
        archived = archive.result()
        assert isinstance(archived, TerminalTab) and archived.archived
        assert ensure.result() is None
        assert calls == ["stop"]
        assert await manager.ensure_tab_tmux_session(process.tab_id) is False
        assert calls == ["stop"], "archived tab recreated its tmux session"
    finally:
        await _finish_lifecycle_calls(tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["tmux", "update", "switch"])
async def test_queued_runtime_writer_reloads_tab_after_delete(
    monkeypatch: MonkeyPatch, operation: str
) -> None:
    manager, process, calls = _make_lifecycle_subject(monkeypatch)
    original_shell, original_env = process.shell, dict(process.env)
    delete_entered, writer_entered = asyncio.Event(), asyncio.Event()
    tasks: list[asyncio.Task[object]] = []
    try:
        async with manager._start_locks[process.tab_id]:
            delete = asyncio.create_task(
                _lifecycle_call(manager, process.tab_id, "delete", delete_entered)
            )
            tasks.append(delete)
            await asyncio.wait_for(delete_entered.wait(), timeout=2.0)
            assert not delete.done()
            writer = asyncio.create_task(
                _lifecycle_call(manager, process.tab_id, operation, writer_entered)
            )
            tasks.append(writer)
            await asyncio.wait_for(writer_entered.wait(), timeout=2.0)
            assert not writer.done(), "writer bypassed the lifecycle lock"
            assert calls == []
        _, pending = await asyncio.wait(tasks, timeout=2.0)
        assert not pending
        assert delete.result() is True
        if operation == "update":
            assert writer.result() is None
        else:
            error = writer.exception()
            assert isinstance(error, KeyError) and error.args == (process.tab_id,)
        assert calls == ["stop"]
        assert process.shell == original_shell and process.env == original_env
        assert manager.processes == {} and manager._tab_order == []
    finally:
        await _finish_lifecycle_calls(tasks)


@pytest.mark.asyncio
async def test_archived_shell_update_does_not_restart_terminal_runtime(
    monkeypatch: MonkeyPatch,
) -> None:
    manager, process, calls = _make_lifecycle_subject(monkeypatch)
    process.archived = True
    result = await manager.update_tab(process.tab_id, shell="new-archived-shell")
    assert result is not None and result.archived
    assert process.shell == "new-archived-shell"
    assert calls == []


@pytest.mark.asyncio
async def test_unarchive_does_not_reenter_its_own_lifecycle_lock(monkeypatch: MonkeyPatch) -> None:
    manager, process, calls = _make_lifecycle_subject(monkeypatch)
    process.archived = True
    task = asyncio.create_task(_lifecycle_call(manager, process.tab_id, "unarchive"))
    try:
        _, pending = await asyncio.wait({task}, timeout=2.0)
        assert not pending, "unarchive deadlocked by calling ensure while holding the tab lock"
        result = task.result()
        assert isinstance(result, TerminalTab) and not result.archived and result.is_active
        assert calls == ["start"]
        assert not manager._start_locks[process.tab_id].locked()
    finally:
        await _finish_lifecycle_calls([task])


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failure", "cancel"])
async def test_delete_failure_or_cancellation_preserves_owner_and_releases_lock(
    monkeypatch: MonkeyPatch, outcome: str
) -> None:
    manager, process, _calls = _make_lifecycle_subject(monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()

    async def incomplete_stop(*, kill_tmux: bool = False) -> None:
        assert kill_tmux is True
        entered.set()
        if outcome == "failure":
            raise RuntimeError("incomplete teardown")
        await release.wait()

    monkeypatch.setattr(process, "stop", incomplete_stop)
    task = asyncio.create_task(_lifecycle_call(manager, process.tab_id, "delete"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        if outcome == "cancel":
            task.cancel()
        _, pending = await asyncio.wait({task}, timeout=2.0)
        assert not pending
        if outcome == "cancel":
            assert task.cancelled()
        else:
            error = task.exception()
            assert isinstance(error, RuntimeError) and str(error) == "incomplete teardown"
        assert manager.processes.get(process.tab_id) is process
        assert manager._tab_order == [process.tab_id]
        assert not manager._start_locks[process.tab_id].locked()
    finally:
        release.set()
        await _finish_lifecycle_calls([task])


@pytest.mark.asyncio
async def test_configure_tmux_compounds_commands_without_fixed_sleep(
    monkeypatch: MonkeyPatch,
) -> None:
    process = TTYDProcess(tab_id="cfg-tab", port=45501, name="cfg")
    process._tmux_session_known_ready = True
    exec_calls: list[tuple[str, ...]] = []

    class _DoneProc:
        returncode = 0

        async def wait(self) -> int:
            return 0

    async def fake_exec(*args: str, **_kwargs: object) -> _DoneProc:
        exec_calls.append(tuple(args))
        return _DoneProc()

    async def forbid_sleep(delay: float) -> None:
        raise AssertionError(f"_configure_tmux must not sleep({delay})")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(asyncio, "sleep", forbid_sleep)

    await process._configure_tmux()
    assert len(exec_calls) == 1
    joined = " ".join(exec_calls[0])
    assert "status off" in joined
    assert "history-limit" in joined
    assert process.tmux_session in exec_calls[0]


@pytest.mark.asyncio
async def test_list_tab_agent_statuses_batches_panes_and_chat_summaries(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from claude_hub.models import AgentStreamEvent, AgentStreamEventType
    from claude_hub.services.agent_stream import store as store_mod
    from claude_hub.services.terminal_runtime import tmux_control

    wm_module = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_module, "STATE_ROOT", tmp_path / "state")
    manager = TTYDManager()
    manager.processes.clear()
    manager._tab_order.clear()
    manager._status_cache.clear()

    now_utc = datetime.now(timezone.utc)
    for idx in range(3):
        tid = f"chat-batch-{idx}"
        st = store_mod.AgentStreamStore("terminal-tabs", f"terminal-tab-{tid}")
        st._replace_rows(
            [
                AgentStreamEvent(
                    stream_sequence=0,
                    session_id=tid,
                    tab_id=tid,
                    agent_type=AgentType.CODEX,
                    created_at=now_utc,
                    turn_id="t1",
                    type=AgentStreamEventType.TEXT_DELTA,
                    payload={"text": f"hello-{idx}"},
                ),
                AgentStreamEvent(
                    stream_sequence=1,
                    session_id=tid,
                    tab_id=tid,
                    agent_type=AgentType.CODEX,
                    created_at=now_utc,
                    turn_id="t1",
                    type=AgentStreamEventType.TURN_COMPLETED,
                    payload={},
                ),
            ]
        )
        proc = TTYDProcess(
            tab_id=tid,
            port=45600 + idx,
            name=f"Chat {idx}",
            cwd=str(tmp_path),
            agent_type=AgentType.CODEX,
            session_kind=SessionKind.CHAT,
        )
        manager.processes[tid] = proc
        manager._tab_order.append(tid)

    live_term = TTYDProcess(
        tab_id="term-live",
        port=45610,
        name="Live Term",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.TERMINAL,
    )
    dead_term = TTYDProcess(
        tab_id="term-dead",
        port=45611,
        name="Dead Term",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.TERMINAL,
    )
    manager.processes[live_term.tab_id] = live_term
    manager.processes[dead_term.tab_id] = dead_term
    manager._tab_order.extend([live_term.tab_id, dead_term.tab_id])

    pane_calls = 0

    async def fake_list_panes(_runtime: object) -> tuple[set[str], dict[str, str | None]]:
        nonlocal pane_calls
        pane_calls += 1
        return {live_term.tmux_session}, {live_term.tmux_session: "claude"}

    exists_calls = 0

    async def fake_exists(_session: str) -> bool:
        nonlocal exists_calls
        exists_calls += 1
        return True

    fg_calls = 0

    async def forbid_fg(self: TTYDProcess) -> str | None:
        nonlocal fg_calls
        fg_calls += 1
        return "claude"

    exec_cmds: list[tuple[str, ...]] = []

    class _CaptureProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return (b"Ready for prompt", b"")

    async def fake_exec(*args: str, **_kwargs: object) -> _CaptureProc:
        exec_cmds.append(tuple(args))
        return _CaptureProc()

    batch_summary_calls = 0
    real_batch = store_mod.read_stream_summaries_batch_sync

    def spy_batch(
        paths: dict[str, Path], *args: object, **kwargs: object
    ) -> dict[str, store_mod.StreamSummary | None]:
        nonlocal batch_summary_calls
        batch_summary_calls += 1
        return real_batch(paths, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(tmux_control, "_tmux_list_session_panes", fake_list_panes)
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", fake_exists)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(store_mod, "read_stream_summaries_batch_sync", spy_batch)
    monkeypatch.setattr(
        ttyd_manager_module, "native_provider_binary_available", lambda _agent: True
    )

    statuses = await manager.list_tab_agent_statuses()
    by_id = {st.tab_id: st for st in statuses}
    assert len(statuses) == 5
    assert pane_calls == 1
    assert batch_summary_calls == 1
    assert exists_calls == 0
    assert fg_calls == 0
    assert len(exec_cmds) == 1 and "capture-pane" in exec_cmds[0]
    assert by_id["chat-batch-0"].last_reply_excerpt == "hello-0"
    assert by_id["chat-batch-2"].last_reply_excerpt == "hello-2"
    assert by_id["term-live"].detail == "claude is waiting"
    assert by_id["term-dead"].status == AgentRuntimeStatus.OFFLINE


def test_defer_state_save_coalesces_batch_saves_and_flushes_after_failure(
    monkeypatch: MonkeyPatch,
) -> None:
    """Batched archives must flush once, never lose a pending save, and restore nesting."""
    manager = TTYDManager.__new__(TTYDManager)
    saves: list[str] = []
    monkeypatch.setattr(manager, "_save_state", lambda: saves.append("save"))

    manager._request_state_save()
    assert saves == ["save"], "an unserialized request still writes immediately"

    with manager.defer_state_save():
        manager._request_state_save()
        manager._request_state_save()
        with manager.defer_state_save():
            manager._request_state_save()
        assert saves == ["save"], "an inner scope must not flush the outer batch"
    assert saves == ["save", "save"], "the outermost scope flushes exactly once"

    with pytest.raises(RuntimeError):
        with manager.defer_state_save():
            manager._request_state_save()
            raise RuntimeError("archive batch aborted")
    assert saves == ["save", "save", "save"], "an aborted batch still flushes committed state"

    flushed = len(saves)
    with manager.defer_state_save():
        pass
    assert len(saves) == flushed, "a scope with no requested save never writes"

    manager._request_state_save()
    assert len(saves) == flushed + 1, "deferral state is fully restored after the failure"


async def test_defer_state_save_survives_out_of_order_overlapping_scopes(
    monkeypatch: MonkeyPatch,
) -> None:
    """Two batches can overlap across awaits; the last one out flushes and never strands the guard."""
    manager = TTYDManager.__new__(TTYDManager)
    saves: list[str] = []
    monkeypatch.setattr(manager, "_save_state", lambda: saves.append("save"))

    a_entered = asyncio.Event()
    b_entered = asyncio.Event()
    a_exited = asyncio.Event()

    async def scope_a() -> None:
        with manager.defer_state_save():
            manager._request_state_save()
            a_entered.set()
            await b_entered.wait()
        a_exited.set()

    async def scope_b() -> None:
        await a_entered.wait()
        with manager.defer_state_save():
            manager._request_state_save()
            b_entered.set()
            await a_exited.wait()

    await asyncio.gather(scope_a(), scope_b())
    assert saves == [
        "save"
    ], "the batch still open keeps deferring, and the last scope flushes once"

    manager._request_state_save()
    assert saves == ["save", "save"], "an out-of-order exit must not leave the guard stuck closed"


# ── Fork idempotency ────────────────────────────────────────────────────────
# One "Fork from here" click must create exactly one session. A fork is slow
# (a fresh tab, a copied event store, a provider seed), so the same user action
# can reach the Hub twice: a double delivery, a transport retry, or a retry
# after the client's own timeout. A client ``request_id`` makes the replay
# answer with the tab the first delivery created instead of forking again.


async def _fork_test_source(manager: TTYDManager, tmp_path: Path) -> TerminalTab:
    """A Chat tab with one durable turn, ready to be forked."""
    from claude_hub.services.agent_stream.store import AgentStreamStore

    source = await manager.create_tab(
        name="Source",
        shell="/bin/zsh",
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
    )
    await AgentStreamStore("terminal-tabs", f"terminal-tab-{source.id}").append(
        _make_turn_event(source.id, "turn-a", 0)
    )
    return source


def _fork_tabs(manager: TTYDManager, source_id: str) -> list[TTYDProcess]:
    return [proc for proc in manager.processes.values() if proc.forked_from_tab_id == source_id]


@pytest.mark.asyncio
async def test_fork_tab_replayed_request_id_returns_the_created_tab(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A repeated request id must answer with the existing fork, not a new one."""
    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13400)
    source = await _fork_test_source(manager, tmp_path)

    first = await manager.fork_tab(source.id, 0, None, "req-1")
    replayed = await manager.fork_tab(source.id, 0, None, "req-1")

    assert first is not None and replayed is not None
    assert replayed.id == first.id, "the replay answers with the tab already created"
    assert replayed.forked_from_ordinal == 0
    assert manager._count_forks(source.id) == 1, "no second physical session"
    assert len(_fork_tabs(manager, source.id)) == 1


@pytest.mark.asyncio
async def test_fork_tab_concurrent_duplicate_request_id_joins_the_same_attempt(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A duplicate that arrives mid-fork joins it instead of creating a tab."""
    from claude_hub.services.agent_stream.store import AgentStreamStore

    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13450)
    source = await _fork_test_source(manager, tmp_path)

    entered = asyncio.Event()
    release = asyncio.Event()
    original_replace_all = AgentStreamStore.replace_all

    async def slow_replace_all(self: AgentStreamStore, events) -> None:
        entered.set()
        await release.wait()
        return await original_replace_all(self, events)

    monkeypatch.setattr(AgentStreamStore, "replace_all", slow_replace_all)

    first = asyncio.create_task(manager.fork_tab(source.id, 0, None, "req-dup"))
    await asyncio.wait_for(entered.wait(), timeout=10)
    # The user's second delivery lands while the first fork is still running.
    second = asyncio.create_task(manager.fork_tab(source.id, 0, None, "req-dup"))
    await asyncio.sleep(0)
    release.set()
    first_tab, second_tab = await asyncio.gather(first, second)

    assert first_tab is not None and second_tab is not None
    assert second_tab.id == first_tab.id, "both callers receive the same fork"
    assert manager._count_forks(source.id) == 1


@pytest.mark.asyncio
async def test_fork_tab_distinct_request_ids_still_fork_twice(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Idempotency must not swallow an intentional second fork of the same turn."""
    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13500)
    source = await _fork_test_source(manager, tmp_path)

    first = await manager.fork_tab(source.id, 0, None, "req-a")
    second = await manager.fork_tab(source.id, 0, None, "req-b")

    assert first is not None and second is not None
    assert second.id != first.id
    assert manager._count_forks(source.id) == 2


@pytest.mark.asyncio
async def test_fork_tab_without_request_id_keeps_forking_each_call(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A client that sends no key keeps the legacy behavior (no accidental cap)."""
    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13550)
    source = await _fork_test_source(manager, tmp_path)

    first = await manager.fork_tab(source.id, 0)
    second = await manager.fork_tab(source.id, 0)

    assert first is not None and second is not None
    assert second.id != first.id
    assert manager._count_forks(source.id) == 2


@pytest.mark.asyncio
async def test_fork_tab_expired_request_id_record_forks_again(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A record past its TTL is pruned, so a later action is not replayed."""
    import time

    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13600)
    source = await _fork_test_source(manager, tmp_path)

    forked = await manager.fork_tab(source.id, 0, None, "req-ttl")
    assert forked is not None
    manager._fork_replay_state()["completed"][(source.id, "req-ttl")] = (
        forked.id,
        time.monotonic() - 1,
    )

    later = await manager.fork_tab(source.id, 0, None, "req-ttl")

    assert later is not None
    assert later.id != forked.id, "an expired record cannot answer a new action"
    assert manager._count_forks(source.id) == 2


@pytest.mark.asyncio
async def test_fork_tab_replay_after_the_fork_was_archived_forks_again(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A recorded fork that has since been archived must not be replayed."""
    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13650)
    source = await _fork_test_source(manager, tmp_path)

    forked = await manager.fork_tab(source.id, 0, None, "req-arch")
    assert forked is not None
    manager.processes[forked.id].archived = True

    replayed = await manager.fork_tab(source.id, 0, None, "req-arch")

    assert replayed is not None
    assert replayed.id != forked.id
    assert replayed.archived is False


@pytest.mark.asyncio
async def test_fork_tab_failed_attempt_is_retryable_with_the_same_request_id(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A failed attempt records nothing, so the retry can still fork."""
    from claude_hub.services.agent_stream.store import AgentStreamStore

    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13700)
    source = await _fork_test_source(manager, tmp_path)

    original_replace_all = AgentStreamStore.replace_all
    attempts: list[int] = []

    async def flaky_replace_all(self: AgentStreamStore, events) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("replace_all failed")
        return await original_replace_all(self, events)

    monkeypatch.setattr(AgentStreamStore, "replace_all", flaky_replace_all)

    with pytest.raises(RuntimeError):
        await manager.fork_tab(source.id, 0, None, "req-fail")
    assert manager._count_forks(source.id) == 0, "the failed fork left no orphan tab"
    assert not manager._fork_replay_state()["inflight"], "the failed attempt released its slot"

    retried = await manager.fork_tab(source.id, 0, None, "req-fail")

    assert retried is not None
    assert manager._count_forks(source.id) == 1


@pytest.mark.asyncio
async def test_fork_tab_replay_answers_after_the_source_was_deleted(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A replay answers with the fork even when the source has since been closed."""
    manager = _make_fork_test_manager(monkeypatch, tmp_path, start_port=13750)
    source = await _fork_test_source(manager, tmp_path)

    forked = await manager.fork_tab(source.id, 0, None, "req-src-gone")
    assert forked is not None
    manager.processes.pop(source.id, None)
    manager._tab_order = [tab_id for tab_id in manager._tab_order if tab_id != source.id]

    replayed = await manager.fork_tab(source.id, 0, None, "req-src-gone")

    assert replayed is not None
    assert replayed.id == forked.id, "the created fork is still the answer to that action"
    assert manager._count_forks(source.id) == 1
