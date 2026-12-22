"""Signal isolation for the shell a provider runs tool commands in.

The guard exists because a provider CLI is the *parent* of the ``bash -c`` shell
it runs a tool command in (the shell tail-call ``exec``s a single command), so a
command that signals its parent kills the resident provider. These tests drive
the real hook through ``BASH_ENV`` and the real guard process, plus the Hub-side
wiring (environment overlay, teardown reason logging, exit annotation).
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, cast

import pytest

from claude_hub.models import (
    AgentType,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    WorkspaceSessionRole,
)
from claude_hub.services.agent_stream.providers import process as process_module
from claude_hub.services.agent_stream.providers import shell_signal_guard as guard
from claude_hub.services.agent_stream.providers.antigravity import AntigravitySession
from claude_hub.services.agent_stream.providers.process import ProcessSession

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX signals only")
guard_platform = pytest.mark.skipif(
    not guard.available(), reason="guard needs POSIX sigtimedwait and posix_spawn"
)

# A stand-in for a provider CLI: it runs a tool command exactly the way ``agy``
# does (``bash -c`` in a direct child, inheriting BASH_ENV) and waits for it.
# Its exit status is therefore the tool command's status, and killing *it* is
# what a misfiring tool command does to a real provider.
_PROVIDER = """\
import subprocess
import sys

process = subprocess.Popen(["/bin/bash", "-c", sys.argv[1]])
code = process.wait()
# Report a signalled shell the way a CLI does (128 + signal) so the test can
# tell "provider survived and reported the command" from "provider was killed".
sys.exit(code if code >= 0 else 128 - code)
"""

# A provider that stays alive and relays a cancel to its tool shell, the way a
# real provider-level Stop does. ``_PROVIDER`` dies on the signal, so it can
# only ever exercise the parent-death path.
_FORWARDING_PROVIDER = """\
import signal
import subprocess
import sys

process = subprocess.Popen(["/bin/bash", "-c", sys.argv[1]])


def _forward(signum, _frame):
    try:
        process.send_signal(signum)
    except OSError:
        pass


signal.signal(signal.SIGTERM, _forward)
code = process.wait()
sys.exit(code if code >= 0 else 128 - code)
"""


def _managed_session(agent_type: AgentType) -> ManagedSession:
    now = datetime.now(timezone.utc)
    return ManagedSession(
        id="sess-1",
        workspace_id="ws-1",
        tab_id="tab-1",
        role=WorkspaceSessionRole.WORKER,
        agent_type=agent_type,
        status=ManagedSessionStatus.IDLE,
        title="test",
        workspace_path="/tmp",
        tmux_session="tmux-1",
        target=ExecutionTarget.LOCAL,
        solo_mode=False,
        created_at=now,
        updated_at=now,
    )


def _guard_env(tmp_path: Path, **overrides: str) -> Dict[str, str]:
    """Environment for a provider whose tool shells should be guarded."""

    env = {key: value for key, value in os.environ.items() if key != "BASH_ENV"}
    # Start from a shape that actually looks like a login session so the test
    # proves the markers are dropped rather than that they were absent.
    env["SSH_CLIENT"] = "203.0.113.9 5555 22"
    # An empty home keeps the guarded command away from the developer's own
    # startup files; the provider's default startup file is a separate test.
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env["HOME"] = str(home)
    assert guard.apply(env, "antigravity", {"CLAUDE_HUB_HOME": str(tmp_path)}) is True
    env[guard.LOG_ENV] = str(tmp_path / "guard.log")
    env.update(overrides)
    return env


def _hook_file(tmp_path: Path) -> Path:
    """The generated hook for ``tmp_path``; fails loudly when it is unwritable."""

    path = guard.hook_path({"CLAUDE_HUB_HOME": str(tmp_path)})
    assert path is not None
    return Path(path)


def _provider(tmp_path: Path, env: Dict[str, str], command: str) -> subprocess.Popen[str]:
    script = tmp_path / "provider.py"
    script.write_text(_PROVIDER, encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, str(script), command],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _forwarding_provider(
    tmp_path: Path, env: Dict[str, str], command: str
) -> subprocess.Popen[str]:
    """A provider that outlives the cancel and forwards it, like a real stop."""

    script = tmp_path / "forwarding_provider.py"
    script.write_text(_FORWARDING_PROVIDER, encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, str(script), command],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_for(condition: Callable[[], bool], timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_pid(path: Path) -> Optional[int]:
    try:
        return int(path.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None


def _guard_log(tmp_path: Path) -> str:
    try:
        return (tmp_path / "guard.log").read_text()
    except FileNotFoundError:
        return ""


# ── environment overlay ─────────────────────────────────────────────────────


def test_guard_env_targets_only_measured_providers(tmp_path: Path) -> None:
    """Enabling the guard where the hook never fires would fake protection."""

    overlay = guard.guard_env("antigravity", {"CLAUDE_HUB_HOME": str(tmp_path)})
    assert overlay[guard.ENABLE_ENV] == "1"
    assert overlay[guard.ENTRY_ENV] == guard.entry_path()
    assert Path(overlay["BASH_ENV"]).is_file()
    assert overlay["BASH_ENV"] == guard.hook_path({"CLAUDE_HUB_HOME": str(tmp_path)})
    for agent_type in ("claude", "codex", "cursor", "maso", "traex"):
        assert guard.guard_env(agent_type, {"CLAUDE_HUB_HOME": str(tmp_path)}) == {}


def test_guard_env_respects_the_escape_hatch(tmp_path: Path) -> None:
    environ = {"CLAUDE_HUB_HOME": str(tmp_path), guard.DISABLE_ENV: "1"}
    assert guard.guard_env("antigravity", environ) == {}
    assert guard.guard_env(
        "antigravity", {"CLAUDE_HUB_HOME": str(tmp_path), guard.DISABLE_ENV: "0"}
    )


def test_guard_env_chains_the_users_own_bash_env(tmp_path: Path) -> None:
    """A user ``BASH_ENV`` must keep working under the guarded shell."""

    outer = str(tmp_path / "user-hook.sh")
    overlay = guard.guard_env("antigravity", {"CLAUDE_HUB_HOME": str(tmp_path), "BASH_ENV": outer})
    assert overlay[guard.OUTER_BASH_ENV] == outer


def test_guard_env_keeps_the_providers_default_startup_file(tmp_path: Path) -> None:
    """The CLI's implicit ``~/.bashrc`` is chained, but only for ``-c`` shells.

    It is kept in its own variable so the hook can apply it to a tool shell
    without also running it inside a launcher script such as ``agyx``.
    """

    overlay = guard.guard_env("antigravity", {"CLAUDE_HUB_HOME": str(tmp_path)})
    assert overlay[guard.DEFAULT_OUTER_ENV] == guard.DEFAULT_BASH_ENV["antigravity"]
    assert guard.OUTER_BASH_ENV not in overlay


def test_apply_clears_a_stale_active_marker(tmp_path: Path) -> None:
    env = {
        "PATH": "/usr/bin:/bin",
        guard.ACTIVE_ENV: "1",
        guard.OUTER_BASH_ENV: "/tmp/stale-startup.sh",
    }
    assert guard.apply(env, "antigravity", {"CLAUDE_HUB_HOME": str(tmp_path)})
    assert guard.ACTIVE_ENV not in env
    # A stale explicit value must not survive and override the real one.
    assert env.get(guard.OUTER_BASH_ENV) is None
    assert env[guard.DEFAULT_OUTER_ENV] == guard.DEFAULT_BASH_ENV["antigravity"]


def test_guard_env_declines_without_an_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guard.sys, "executable", "")
    assert guard.guard_env("antigravity", {"CLAUDE_HUB_HOME": str(tmp_path)}) == {}


def test_hook_file_is_content_addressed_and_private(tmp_path: Path) -> None:
    environ = {"CLAUDE_HUB_HOME": str(tmp_path)}
    first = guard.hook_path(environ)
    second = guard.hook_path(environ)
    assert first == second
    assert first is not None
    path = Path(first)
    assert path.stat().st_mode & 0o077 == 0
    assert path.parent.stat().st_mode & 0o077 == 0
    text = path.read_text()
    assert guard.ACTIVE_ENV in text
    assert guard.PYTHON_ENV in text
    assert "BASH_EXECUTION_STRING" in text


def test_hook_path_falls_back_to_none_when_unwritable(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    assert guard.hook_path({"CLAUDE_HUB_HOME": str(blocked / "hub")}) is None


# ── guarded shell behavior ──────────────────────────────────────────────────


@guard_platform
def test_apply_drops_remote_shell_markers_and_installs_the_hook(tmp_path: Path) -> None:
    """bash prefers ``~/.bashrc`` over ``BASH_ENV`` in a remote-shell shape."""

    env: Dict[str, str] = {
        "PATH": "/usr/bin:/bin",
        "SSH_CLIENT": "203.0.113.9 5555 22",
        "SSH2_CLIENT": "203.0.113.9 5555 22",
        "SSH_CONNECTION": "203.0.113.9 5555 198.51.100.4 22",
    }
    assert guard.apply(env, "antigravity", {"CLAUDE_HUB_HOME": str(tmp_path)})
    assert "SSH_CLIENT" not in env and "SSH2_CLIENT" not in env
    # Informational markers bash does not act on are left alone.
    assert env["SSH_CONNECTION"] == "203.0.113.9 5555 198.51.100.4 22"
    assert Path(env["BASH_ENV"]).is_file()


@guard_platform
def test_hook_fires_in_a_login_shaped_environment(tmp_path: Path) -> None:
    """The guard must not depend on the ambient environment's shape."""

    env = _guard_env(tmp_path)
    completed = subprocess.run(
        ["/bin/bash", "-c", "echo GUARDED"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0
    assert completed.stdout.strip() == "GUARDED"
    assert "guarded child=" in _guard_log(tmp_path)


@guard_platform
def test_exit_code_and_streams_are_preserved(tmp_path: Path) -> None:
    env = _guard_env(tmp_path)
    completed = subprocess.run(
        ["/bin/bash", "-c", 'printf "out1\\n"; printf "err1\\n" >&2; exit 7'],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 7
    assert completed.stdout == "out1\n"
    assert completed.stderr == "err1\n"


@guard_platform
def test_pipeline_and_large_output_are_preserved(tmp_path: Path) -> None:
    env = _guard_env(tmp_path)
    completed = subprocess.run(
        ["/bin/bash", "-c", "seq 1 2000 | tail -n 2; printf 'x%.0s' {1..50000}"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0
    assert completed.stdout.startswith("1999\n2000\n")
    assert len(completed.stdout) == len("1999\n2000\n") + 50000


@guard_platform
def test_upward_sigterm_is_absorbed_and_provider_survives(tmp_path: Path) -> None:
    """The regression: a tool command that TERMs its parent must not kill it."""

    env = _guard_env(tmp_path)
    command = (
        'python3 -c "import os,signal,sys,time;'
        "os.kill(os.getppid(), signal.SIGTERM);time.sleep(0.2);"
        "print('SURVIVED');print('ERR_KEPT', file=sys.stderr)\""
    )
    provider = _provider(tmp_path, env, command)
    stdout, stderr = provider.communicate(timeout=40)
    assert provider.returncode == 0, stderr
    assert "SURVIVED" in stdout
    assert "ERR_KEPT" in stderr
    log = _guard_log(tmp_path)
    assert "upward signal" in log
    assert "absorbed" in log


@guard_platform
def test_unguarded_shell_really_kills_the_provider(tmp_path: Path) -> None:
    """Control case for the test above: without the hook the provider dies."""

    env = {key: value for key, value in os.environ.items() if key != "BASH_ENV"}
    command = (
        'python3 -c "import os,signal,time;'
        "os.kill(os.getppid(), signal.SIGTERM);time.sleep(0.2);print('SURVIVED')\""
    )
    provider = _provider(tmp_path, env, command)
    provider.communicate(timeout=40)
    assert provider.returncode == -signal.SIGTERM


@guard_platform
def test_child_killpg_cannot_reach_the_provider(tmp_path: Path) -> None:
    """``killpg(0)`` from inside the command only hits the guarded group."""

    env = _guard_env(tmp_path)
    command = 'python3 -c "import os,signal;os.kill(0, signal.SIGTERM)"'
    provider = _provider(tmp_path, env, command)
    _, stderr = provider.communicate(timeout=40)
    # The provider survived and reported the command's signalled status; a
    # provider killed by the group signal would exit with -SIGTERM instead.
    assert provider.returncode == 128 + signal.SIGTERM, stderr


@guard_platform
def test_nohup_background_daemon_does_not_block_the_shell(tmp_path: Path) -> None:
    env = _guard_env(tmp_path)
    started = time.monotonic()
    completed = subprocess.run(
        ["/bin/bash", "-c", "nohup sleep 60 >/dev/null 2>&1 & echo STARTED $!"],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    elapsed = time.monotonic() - started
    # The test owns the daemon it started: the guard deliberately leaves it
    # alone, so assert it really survived and clean it up here instead of
    # leaking a process per run.
    daemon_pid = int(completed.stdout.split()[1]) if completed.stdout.strip() else 0
    try:
        assert completed.returncode == 0
        assert "STARTED" in completed.stdout
        assert elapsed < 10
        assert daemon_pid and _alive(daemon_pid), "nohup daemon was reaped by the guard"
    finally:
        if daemon_pid:
            try:
                os.kill(daemon_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@guard_platform
def test_provider_death_reaps_the_guarded_group(tmp_path: Path) -> None:
    """A Stop kills the provider; its tool session must not outlive it."""

    env = _guard_env(tmp_path)
    pidfile = tmp_path / "command.pid"
    provider = _provider(tmp_path, env, f"echo $$ > {pidfile}; exec sleep 120")
    assert _wait_for(lambda: _read_pid(pidfile) is not None)
    command_pid = _read_pid(pidfile)
    assert command_pid is not None and _alive(command_pid)
    provider.terminate()
    assert provider.wait(timeout=20) == -signal.SIGTERM
    assert _wait_for(
        lambda: not _alive(command_pid), timeout=20
    ), "guarded command outlived the provider"
    assert "draining group" in _guard_log(tmp_path)


@guard_platform
def test_downward_sigterm_cancels_the_guarded_group(tmp_path: Path) -> None:
    """A signal from the parent provider is a real cancel and must be forwarded."""

    env = _guard_env(tmp_path)
    pidfile = tmp_path / "command.pid"
    # ``_FORWARDING_PROVIDER`` relays its own SIGTERM to the shell it started,
    # which is exactly what a provider-level cancel does. ``_PROVIDER`` cannot
    # serve here: it has no handler, so signalling it only exercises the
    # parent-death teardown.
    provider = _forwarding_provider(
        tmp_path,
        env,
        f'echo $$ > {pidfile}; trap "exit 143" TERM; while true; do sleep 0.05; done',
    )
    assert _wait_for(lambda: _read_pid(pidfile) is not None)
    command_pid = _read_pid(pidfile)
    provider.send_signal(signal.SIGTERM)
    provider.wait(timeout=20)
    assert command_pid is not None
    assert _wait_for(lambda: not _alive(command_pid), timeout=20)
    log = _guard_log(tmp_path)
    assert "downward signal" in log, log
    assert "forwarding to group" in log, log


@guard_platform
def test_disabled_guard_runs_the_command_unchanged(tmp_path: Path) -> None:
    env = _guard_env(tmp_path, **{guard.DISABLE_ENV: "1"})
    completed = subprocess.run(
        ["/bin/bash", "-c", "echo PLAIN; exit 3"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 3
    assert completed.stdout.strip() == "PLAIN"
    assert _guard_log(tmp_path) == ""


@guard_platform
def test_hook_stays_inert_for_script_shells(tmp_path: Path) -> None:
    """Only ``-c`` commands are guarded; a script keeps its own parent."""

    env = _guard_env(tmp_path)
    script = tmp_path / "plain.sh"
    script.write_text("#!/bin/bash\necho SCRIPT_OK\n", encoding="utf-8")
    completed = subprocess.run(
        ["/bin/bash", str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0
    assert completed.stdout.strip() == "SCRIPT_OK"
    assert _guard_log(tmp_path) == ""


@guard_platform
def test_script_wrapper_does_not_disable_the_hook(tmp_path: Path) -> None:
    """A start-up script (the CLI's launcher) must not consume the hook.

    ``agy`` runs through the ``agyx`` bash wrapper, which ``exec``s the CLI. A
    non-``-c`` shell sources the hook too; replacing ``BASH_ENV`` there would be
    inherited by the CLI and silently disable the guard for every tool shell.
    """

    script = tmp_path / "provider.py"
    script.write_text(_PROVIDER, encoding="utf-8")
    wrapper = tmp_path / "wrapper.sh"
    wrapper.write_text(f'#!/bin/bash\nexec "{sys.executable}" "{script}" "$1"\n', encoding="utf-8")
    wrapper.chmod(0o700)
    env = _guard_env(tmp_path)
    completed = subprocess.run(
        [str(wrapper), "echo WRAPPER_OK"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    assert "WRAPPER_OK" in completed.stdout
    assert "guarded child=" in _guard_log(tmp_path), "wrapper script consumed the hook"


@guard_platform
def test_grandchild_outliving_a_dead_leader_is_drained_on_provider_death(tmp_path: Path) -> None:
    """A multi-command call: the leader dies on ``TERM``, its child must not leak.

    This is the shape a real tool call has (``worker.py; echo AFTER``): the
    shell leader exits within milliseconds of ``SIGTERM`` while a grandchild is
    still running or trapping it. Reaping only the leader would cut the grace
    budget short and leave the grandchild behind.
    """

    env = _guard_env(tmp_path)
    pidfile = tmp_path / "grandchild.pid"
    leaderfile = tmp_path / "leader.pid"
    command = (
        f"echo $$ > {leaderfile}; "
        f"( trap '' TERM; echo $BASHPID > {pidfile}; while :; do sleep 0.05; done ) & wait"
    )
    provider = _provider(tmp_path, env, command)
    try:
        assert _wait_for(lambda: _read_pid(pidfile) is not None)
        grandchild = _read_pid(pidfile)
        assert grandchild is not None and _alive(grandchild)
        provider.terminate()
        provider.wait(timeout=20)
        assert _wait_for(
            lambda: not _alive(grandchild), timeout=20
        ), "grandchild outlived the reaped leader"
        log = _guard_log(tmp_path)
        assert "SIGKILL" in log, log
    finally:
        if provider.poll() is None:  # pragma: no cover - defensive
            provider.kill()
            provider.wait(timeout=10)


@guard_platform
def test_provider_startup_file_still_applies_to_the_command(tmp_path: Path) -> None:
    """The guard must not swallow the CLI's own ``BASH_ENV=~/.bashrc``."""

    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("export FROM_BASHRC=1\n", encoding="utf-8")
    env = _guard_env(tmp_path)
    env["HOME"] = str(home)
    completed = subprocess.run(
        ["/bin/bash", "-c", 'echo "RC=${FROM_BASHRC:-missing}"'],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0
    assert "RC=1" in completed.stdout


@guard_platform
def test_launcher_script_does_not_source_the_providers_startup_file(tmp_path: Path) -> None:
    """The CLI's implicit ``~/.bashrc`` belongs to tool shells, not launchers.

    ``agyx`` is a bash script that ``exec``s ``agy``. Sourcing ``~/.bashrc``
    while starting it would run the user's rc twice (before ``agy`` and inside
    every tool shell) and let it print over the launcher's own output.
    """

    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("echo BASHRC_NOISE\nexport FROM_BASHRC=1\n", encoding="utf-8")
    wrapper = tmp_path / "launcher.sh"
    wrapper.write_text('#!/bin/bash\necho "LAUNCHER=${FROM_BASHRC:-clean}"\n', encoding="utf-8")
    wrapper.chmod(0o700)
    env = _guard_env(tmp_path)
    env["HOME"] = str(home)
    completed = subprocess.run([str(wrapper)], env=env, capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr
    assert "LAUNCHER=clean" in completed.stdout
    assert "BASHRC_NOISE" not in completed.stdout


@guard_platform
def test_a_stale_generated_hook_in_the_environment_cannot_recurse(tmp_path: Path) -> None:
    """An ambient ``BASH_ENV`` from an older Hub build must not nest hooks.

    The hook is content addressed, so an upgrade leaves the previous digest in
    any inherited environment. Treating it as the user's own startup file made
    hook B source hook A, which read the same variable and sourced itself until
    bash died with ``SIGSEGV``.
    """

    hook = _hook_file(tmp_path)
    stale = hook.parent / "hook-000000000000.sh"
    stale.write_text(guard.hook_text(), encoding="utf-8")
    stale.chmod(0o600)
    wrapper = tmp_path / "launcher.sh"
    wrapper.write_text("#!/bin/bash\necho LAUNCHED\n", encoding="utf-8")
    wrapper.chmod(0o700)

    env = {key: value for key, value in os.environ.items() if key != "BASH_ENV"}
    env["BASH_ENV"] = str(stale)
    env["HOME"] = str(tmp_path / "home")
    assert guard.apply(env, "antigravity", {"CLAUDE_HUB_HOME": str(tmp_path)}, hub_pid=os.getpid())
    assert env["BASH_ENV"] != str(stale)
    assert env.get(guard.OUTER_BASH_ENV) is None, "stale hook chained as the user startup file"

    completed = subprocess.run([str(wrapper)], env=env, capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr
    assert "LAUNCHED" in completed.stdout

    # Belt and braces: even handed the stale hook plus a stale outer value, the
    # hook must refuse to source itself.
    looping = dict(env)
    looping["BASH_ENV"] = str(stale)
    looping[guard.OUTER_BASH_ENV] = str(stale)
    completed = subprocess.run(
        ["/bin/bash", "-c", "echo OK"], env=looping, capture_output=True, text=True, timeout=30
    )
    assert completed.returncode == 0, completed.stderr
    assert "OK" in completed.stdout


@guard_platform
def test_declining_apply_scrubs_an_ambient_guard_environment(tmp_path: Path) -> None:
    """An unsupported provider must not inherit a live hook from its parent."""

    hook = _hook_file(tmp_path)
    env = {key: value for key, value in os.environ.items() if key != "BASH_ENV"}
    env.update(
        {
            "BASH_ENV": str(hook),
            guard.ACTIVE_ENV: "1",
            guard.ENABLE_ENV: "1",
            guard.PYTHON_ENV: sys.executable,
            guard.ENTRY_ENV: guard.entry_path(),
            guard.OUTER_BASH_ENV: "/tmp/user-hook.sh",
            guard.DEFAULT_OUTER_ENV: "~/.bashrc",
            guard.HUB_PID_ENV: str(os.getpid()),
            guard.LOG_ENV: str(tmp_path / "guard.log"),
        }
    )
    assert guard.apply(env, "claude", {"CLAUDE_HUB_HOME": str(tmp_path)}) is False
    for name in guard.GUARD_ENV_NAMES:
        assert name not in env, name
    assert guard.ACTIVE_ENV not in env
    # The hook was wrapping a user startup file: declining gives that file back
    # instead of deleting it, so the provider's shells start the same way.
    assert env["BASH_ENV"] == "/tmp/user-hook.sh"


@guard_platform
def test_disabled_apply_scrubs_the_hook_it_was_handed(tmp_path: Path) -> None:
    """The escape hatch wins even when the environment already carries a hook."""

    hook = _hook_file(tmp_path)
    env = {"PATH": "/usr/bin:/bin", "BASH_ENV": str(hook), guard.DISABLE_ENV: "1"}
    assert guard.apply(env, "antigravity") is False
    assert "BASH_ENV" not in env and guard.DISABLE_ENV in env


@guard_platform
def test_cancelled_startup_does_not_run_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel that lands before the guard starts must not orphan the command."""

    marker = tmp_path / "ran"
    monkeypatch.setattr(guard.os, "getppid", lambda: 1)
    assert guard.run("/bin/bash", f"touch {marker}") == 128 + signal.SIGTERM
    assert not marker.exists(), "a cancelled tool call still ran"


@guard_platform
def test_run_does_not_leak_its_blocked_signal_mask(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard blocks signals; a plain return must hand back the old mask.

    Every child inherits the mask, so a guard that returns without restoring it
    leaves SIGTERM blocked for whatever the caller starts next -- which looks
    exactly like ``Stop`` silently failing.
    """

    monkeypatch.setattr(guard.os, "getppid", lambda: 1)
    before = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    guard.run("/bin/bash", "true")
    after = signal.pthread_sigmask(signal.SIG_SETMASK, before)
    assert after == before
    assert not (after & set(guard.GUARDED_SIGNALS))


@guard_platform
def test_shell_name_options_and_pipefail_are_preserved(tmp_path: Path) -> None:
    """``$0``, ``$@``, ``-e`` and ``pipefail`` must survive the extra shell level."""

    env = _guard_env(tmp_path)

    def both(
        argv: List[str],
    ) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
        unguarded = subprocess.run(
            argv,
            env={key: value for key, value in os.environ.items() if key != "BASH_ENV"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        guarded = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
        return unguarded, guarded

    # ``$0`` and every positional argument must match the unguarded shell
    # exactly, including the ``bash -c cmd name a b`` shape.
    unguarded, guarded = both(["/bin/bash", "-c", 'echo "$0|$1|$2"', "myname", "foo", "bar"])
    assert guarded.stdout == unguarded.stdout == "myname|foo|bar\n"

    unguarded, guarded = both(["/bin/bash", "-c", "echo $0"])
    assert guarded.stdout == unguarded.stdout

    errexit = subprocess.run(
        ["/bin/bash", "-e", "-c", "false; echo SHOULD_NOT_RUN"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert errexit.returncode == 1
    assert "SHOULD_NOT_RUN" not in errexit.stdout

    pipefail = subprocess.run(
        ["/bin/bash", "-o", "pipefail", "-c", "false | true"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert pipefail.returncode == 1

    # ``-f`` is one of the options the guard now carries across; without it a
    # glob would expand where the caller asked for a literal.
    unguarded, guarded = both(["/bin/bash", "-f", "-c", "echo /tmp/*"])
    assert guarded.stdout == unguarded.stdout


def _start_guarded_shell(
    tmp_path: Path, env: Dict[str, str], command: str
) -> subprocess.Popen[bytes]:
    """Start a tool shell and return a handle whose pid *is* the guard.

    The ``BASH_ENV`` hook ``exec``s the guard in the shell's own pid, so
    signalling the returned process exercises the true downward-cancel path
    with this test process as the authority -- no nesting involved.
    """

    return subprocess.Popen(
        ["/bin/bash", "-c", command],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


@guard_platform
def test_downward_sigterm_kills_the_group_and_reports_the_signal(tmp_path: Path) -> None:
    """A cancel from the provider is forwarded, drained, and reported as a signal."""

    env = _guard_env(tmp_path)
    pidfile = tmp_path / "command.pid"
    guard_process = _start_guarded_shell(tmp_path, env, f"echo $$ > {pidfile}; exec sleep 120")
    try:
        assert _wait_for(lambda: _read_pid(pidfile) is not None)
        command_pid = _read_pid(pidfile)
        assert command_pid is not None and _alive(command_pid)
        guard_process.send_signal(signal.SIGTERM)
        assert guard_process.wait(timeout=20) == -signal.SIGTERM
        assert _wait_for(lambda: not _alive(command_pid), timeout=20)
        log = _guard_log(tmp_path)
        assert "downward signal" in log and "forwarding to group" in log
        assert "upward signal" not in log
    finally:
        if guard_process.poll() is None:  # pragma: no cover - defensive
            guard_process.kill()
            guard_process.wait(timeout=10)


@guard_platform
def test_forwarded_cancel_escalates_to_sigkill_for_a_trapping_command(tmp_path: Path) -> None:
    """A command that ignores the cancel must still die, and as a signal.

    This is the ``SIGKILL`` status-fidelity path: the guard escalates, then
    reports the death by ``SIGKILL`` instead of an exit code of ``137``.
    """

    env = _guard_env(tmp_path)
    pidfile = tmp_path / "command.pid"
    guard_process = _start_guarded_shell(
        tmp_path, env, f"echo $$ > {pidfile}; trap '' TERM; while :; do sleep 0.05; done"
    )
    try:
        assert _wait_for(lambda: _read_pid(pidfile) is not None)
        command_pid = _read_pid(pidfile)
        assert command_pid is not None
        guard_process.send_signal(signal.SIGTERM)
        assert guard_process.wait(timeout=30) == -signal.SIGKILL
        assert _wait_for(lambda: not _alive(command_pid), timeout=20)
        log = _guard_log(tmp_path)
        assert "grace expired; SIGKILL group" in log, log
    finally:
        if guard_process.poll() is None:  # pragma: no cover - defensive
            guard_process.kill()
            guard_process.wait(timeout=10)


@guard_platform
def test_signal_ignoring_grandchild_is_drained_on_provider_death(tmp_path: Path) -> None:
    """A ``TERM``-trapping descendant must not outlive the provider."""

    env = _guard_env(tmp_path)
    pidfile = tmp_path / "command.pid"
    command = f"echo $$ > {pidfile}; trap '' TERM; while true; do sleep 0.05; done"
    provider = _provider(tmp_path, env, command)
    try:
        assert _wait_for(lambda: _read_pid(pidfile) is not None)
        command_pid = _read_pid(pidfile)
        assert command_pid is not None
        provider.terminate()
        provider.wait(timeout=20)
        # The grace period expires first; the group is then SIGKILLed.
        assert _wait_for(
            lambda: not _alive(command_pid), timeout=20
        ), "signal-ignoring descendant outlived the provider"
    finally:
        if provider.poll() is None:  # pragma: no cover - defensive
            provider.kill()
            provider.wait(timeout=10)


@guard_platform
def test_terminal_stdin_does_not_stop_the_guarded_command(tmp_path: Path) -> None:
    """A tty-reading command must stay in the foreground group (no SIGTTIN)."""

    import pty

    master, slave = pty.openpty()
    env = _guard_env(tmp_path)
    try:
        process = subprocess.Popen(
            ["/bin/bash", "-c", "read -r line; echo GOT=$line"],
            env=env,
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        os.close(slave)
        os.write(master, b"hello-tty\n")
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr
        assert "GOT=hello-tty" in stdout
    finally:
        os.close(master)


# ── Hub-side wiring ─────────────────────────────────────────────────────────


class _RecordingLogger:
    def __init__(self) -> None:
        self.infos: List[str] = []
        self.warnings: List[str] = []

    def info(self, message: str, *args: Any, **kwargs: Any) -> None:
        self.infos.append(message % args if args else message)

    def warning(self, message: str, *args: Any, **kwargs: Any) -> None:
        self.warnings.append(message % args if args else message)

    def debug(self, message: str, *args: Any, **kwargs: Any) -> None:
        pass

    def exception(self, message: str, *args: Any, **kwargs: Any) -> None:
        pass


class _Runtime:
    def __init__(self, logger: _RecordingLogger, home: Optional[Path] = None) -> None:
        self._logger = logger
        self._home = home

    def logger(self) -> _RecordingLogger:
        return self._logger

    def runtime_home(self) -> Path:
        return self._home or Path(os.environ.get("CLAUDE_HUB_HOME", "/tmp"))

    def stderr_buffer_max(self) -> int:  # pragma: no cover - unused here
        return 4096


class _Transport(ProcessSession):
    """Minimal ProcessSession double: process lifecycle plus env overlay."""

    def __init__(self, session: ManagedSession, logger: _RecordingLogger) -> None:
        super().__init__(session)
        self._transport_runtime = _Runtime(logger)
        self.logger = logger

    @property
    def _runtime(self) -> Any:
        """Only logging and ``stderr_buffer_max`` are used by these tests."""

        return self._transport_runtime

    def _build_command(self) -> List[str]:  # pragma: no cover - unused here
        return []

    async def _send_text(self, text: str) -> None:  # pragma: no cover - unused
        raise AssertionError("_send_text must not be used")


@guard_platform
def test_guard_only_reassigns_a_terminal_it_owns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``tcsetpgrp`` from a background group raises SIGTTOU and stops the guard.

    A stopped guard cannot forward a cancel or reap the group, so the call is
    skipped entirely unless this process already owns the foreground.
    """

    calls: List[tuple[int, ...]] = []
    monkeypatch.setattr(guard.os, "isatty", lambda fd: True)
    monkeypatch.setattr(guard.os, "tcsetpgrp", lambda *args: calls.append(args))

    # Background group: the terminal belongs to someone else.
    monkeypatch.setattr(guard.os, "getpgrp", lambda: 999)
    monkeypatch.setattr(guard.os, "tcgetpgrp", lambda fd: 424242)
    assert guard._take_foreground(1234) is None
    assert calls == []

    # Foreground group: hand the terminal to the command, then restore it.
    monkeypatch.setattr(guard.os, "tcgetpgrp", lambda fd: 999)
    assert guard._take_foreground(1234) == 999
    assert calls == [(0, 1234)]
    guard._restore_foreground(999)
    assert calls[-1] == (0, 999)


@posix_only
@pytest.mark.asyncio
async def test_terminate_process_logs_reason_and_records_it(tmp_path: Path) -> None:
    logger = _RecordingLogger()
    transport = _Transport(_managed_session(AgentType.ANTIGRAVITY), logger)
    process = await transport._spawn_subprocess(["/bin/bash", "-c", "sleep 30"], env=None)
    transport._process = process
    assert transport._last_teardown_reason is None
    await transport._terminate_process(reason="stop")
    assert transport._last_teardown_reason == "stop"
    assert any("reason=stop" in line for line in logger.infos)
    assert any(f"pid={process.pid}" in line for line in logger.infos)
    assert not _alive(process.pid)


@posix_only
@pytest.mark.asyncio
async def test_spawn_forgets_the_previous_teardown_reason(tmp_path: Path) -> None:
    logger = _RecordingLogger()
    transport = _Transport(_managed_session(AgentType.ANTIGRAVITY), logger)
    first = await transport._spawn_subprocess(["/bin/bash", "-c", "sleep 30"], env=None)
    transport._process = first
    await transport._terminate_process(reason="turn-rollover")
    second = await transport._spawn_subprocess(["/bin/bash", "-c", "sleep 30"], env=None)
    transport._process = second
    assert transport._last_teardown_reason is None
    await transport._terminate_process(reason="stop")


@posix_only
def test_describe_returncode_names_the_signal() -> None:
    assert ProcessSession._describe_returncode(-signal.SIGTERM) == (
        "provider was killed by SIGTERM"
    )
    assert ProcessSession._describe_returncode(-signal.SIGKILL) == (
        "provider was killed by SIGKILL"
    )
    assert ProcessSession._describe_returncode(1) == "provider exited with code 1"


@posix_only
@pytest.mark.asyncio
async def test_build_provider_env_installs_the_guard_only_for_antigravity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(tmp_path))
    monkeypatch.setattr(process_module, "_SHELL_GUARD_LOGGED", set())
    logger = _RecordingLogger()
    guarded = _Transport(_managed_session(AgentType.ANTIGRAVITY), logger)
    source = {"PATH": "/usr/bin:/bin", "SSH_CLIENT": "1.2.3.4 1 2"}
    env = guarded._spawn_environment(source)
    assert env is not None
    assert env[guard.ENABLE_ENV] == "1"
    assert "SSH_CLIENT" not in env
    assert Path(env["BASH_ENV"]).is_file()
    assert guarded._shell_signal_guard_active is True
    # The caller's environment is never mutated by the overlay.
    assert source["PATH"] == "/usr/bin:/bin" and "BASH_ENV" not in source
    assert any("shell signal guard enabled" in line for line in logger.infos)

    plain = _Transport(_managed_session(AgentType.CLAUDE), _RecordingLogger())
    assert plain._spawn_environment({"PATH": "/usr/bin:/bin"}) == {"PATH": "/usr/bin:/bin"}
    assert plain._shell_signal_guard_active is False


class _AntigravityWithRuntime(AntigravitySession):
    """Antigravity transport over a stub runtime: only env building is exercised."""

    def __init__(self, session: ManagedSession, runtime: Any) -> None:
        super().__init__(session)
        self._transport_runtime = runtime

    @property
    def _runtime(self) -> Any:
        return self._transport_runtime


def _antigravity_double(logger: _RecordingLogger, guarded: bool) -> Any:
    return SimpleNamespace(
        session=SimpleNamespace(
            id="sess-1",
            tab_id="tab-1",
            agent_type=SimpleNamespace(value="antigravity"),
        ),
        _process=SimpleNamespace(pid=4242),
        _runtime=SimpleNamespace(logger=lambda: logger),
        _exit_error="provider was killed by SIGTERM",
        _shell_signal_guard_active=guarded,
        _describe_returncode=ProcessSession._describe_returncode,
    )


@posix_only
@pytest.mark.asyncio
async def test_antigravity_spawn_environment_carries_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The override that skips proxy selection must still install the guard."""

    monkeypatch.setenv("CLAUDE_HUB_HOME", str(tmp_path))
    logger = _RecordingLogger()
    runtime = SimpleNamespace(
        provider_subprocess_env=lambda provider, inherited, overrides: {
            "PATH": "/usr/bin:/bin",
            "SSH_CLIENT": "203.0.113.9 5555 22",
        },
        logger=lambda: logger,
        runtime_home=lambda: tmp_path,
    )
    session = _AntigravityWithRuntime(_managed_session(AgentType.ANTIGRAVITY), runtime)
    configured = await session._build_provider_env()
    # The configuration env stays guard-free: it feeds the launch fingerprint.
    assert guard.ENABLE_ENV not in configured
    env = session._spawn_environment(configured)
    assert env is not None
    assert env[guard.ENABLE_ENV] == "1"
    assert Path(env["BASH_ENV"]).is_file()
    assert guard.HUB_PID_ENV in env
    assert "SSH_CLIENT" not in env
    assert session._shell_signal_guard_active is True


@posix_only
def test_antigravity_names_an_unrequested_signal_death() -> None:
    logger = _RecordingLogger()
    fake = _antigravity_double(logger, guarded=True)
    AntigravitySession._explain_unrequested_signal_death(cast(Any, fake), -signal.SIGTERM, 4)
    assert "tool-shell guard was installed" in fake._exit_error
    # A guarded tool shell is *absorbed*, so the guarded text must not point at
    # it as the likely origin -- that connective was backwards.
    assert "absorbs this signal" in fake._exit_error
    assert "a likely origin is a command inside" not in fake._exit_error
    assert "likelier origin" in fake._exit_error
    # Hedged, not asserted as fact: Hub sees the exit status, not the sender.
    assert "was not sent by Hub" in fake._exit_error
    warning = next(line for line in logger.warnings if "unrequested SIGTERM" in line)
    assert "guard=enabled" in warning and "upward=True" in warning


@posix_only
def test_antigravity_says_the_guard_was_absent_when_it_was_absent() -> None:
    """Without the overlay the text must not imply a guarded tool shell."""

    logger = _RecordingLogger()
    fake = _antigravity_double(logger, guarded=False)
    AntigravitySession._explain_unrequested_signal_death(cast(Any, fake), -signal.SIGTERM, 4)
    assert "guard was not installed" in fake._exit_error
    assert "plausible origin" in fake._exit_error
    assert "likelier origin" not in fake._exit_error
    warning = next(line for line in logger.warnings if "unrequested SIGTERM" in line)
    assert "guard=disabled" in warning


@posix_only
def test_antigravity_does_not_blame_the_tool_shell_for_sigkill() -> None:
    """The guard cannot absorb ``SIGKILL``, so a tool command may well send it.

    The text must not claim a tool shell *cannot* be the sender (that would be a
    false absolute: ``kill -9 $PPID`` from a tool command reaches the CLI
    whether or not the guard is installed) and must still name the other
    plausible causes.
    """

    logger = _RecordingLogger()
    fake = _antigravity_double(logger, guarded=False)
    AntigravitySession._explain_unrequested_signal_death(cast(Any, fake), -signal.SIGKILL, 4)
    assert "cannot intercept this signal" in fake._exit_error
    assert "targets the CLI directly" in fake._exit_error
    assert "OOM killer" in fake._exit_error
    assert "cannot send this signal" not in fake._exit_error
    assert "was not sent by Hub" in fake._exit_error
    warning = next(line for line in logger.warnings if "unrequested SIGKILL" in line)
    assert "upward=False" in warning


# ── third review round: the hook must leave no trace of itself ──────────────
#
# The hook runs inside the tool shell's own process, so anything it leaks is
# visible to the command and to the caller: hook variables under ``bash -a``,
# hook internals under ``bash -x``, a rewritten ``BASH_ENV`` the provider never
# asked for, or a startup file that sees a different ``$BASH_ENV`` than an
# unguarded shell would. Each test compares the guarded run against the
# provider's own unguarded shape instead of asserting a literal.


def _provider_env(tmp_path: Path, **overrides: str) -> Dict[str, str]:
    """The environment a provider would have *before* Hub installs the guard."""

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "TERM": "dumb",
        # ``agy`` installs this for its tool shells; the guard must reproduce it.
        "BASH_ENV": guard.DEFAULT_BASH_ENV["antigravity"],
    }
    env.update(overrides)
    return env


def _guarded(provider_env: Dict[str, str], tmp_path: Path) -> Dict[str, str]:
    env = dict(provider_env)
    assert guard.apply(env, "antigravity", provider_env, runtime_home=tmp_path / "rt") is True
    env[guard.LOG_ENV] = str(tmp_path / "guard.log")
    return env


def _run(
    argv: List[str], env: Dict[str, str], cwd: Optional[Path] = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        env=env,
        cwd=None if cwd is None else str(cwd),
        capture_output=True,
        text=True,
        timeout=60,
    )


@guard_platform
def test_hook_hides_its_own_setup_from_bash_xtrace(tmp_path: Path) -> None:
    """``bash -x`` must trace the command, not nineteen lines of hook internals."""

    provider_env = _provider_env(tmp_path)
    guarded = _run(["/bin/bash", "-x", "-c", "echo hi"], _guarded(provider_env, tmp_path))
    unguarded = _run(["/bin/bash", "-x", "-c", "echo hi"], provider_env)
    assert guarded.stderr == unguarded.stderr
    assert guarded.stderr == "+ echo hi\n"
    assert "_guard_" not in guarded.stderr


@guard_platform
def test_bash_xtrace_still_applies_to_a_launcher_script(tmp_path: Path) -> None:
    """Turning ``-x`` off for the hook must not turn it off for the script."""

    script = tmp_path / "launcher.sh"
    script.write_text("echo hi\n", encoding="utf-8")
    guarded = _run(["/bin/bash", "-x", str(script)], _guarded(_provider_env(tmp_path), tmp_path))
    # The trace line for the script's own command proves ``-x`` was restored.
    assert "+ echo hi\n" in guarded.stderr
    assert "_guard_" not in guarded.stderr


@guard_platform
def test_hook_does_not_export_its_variables_under_allexport(tmp_path: Path) -> None:
    """``bash -a`` auto-exports every assignment; the hook's own must not leak."""

    guarded_env = _guarded(_provider_env(tmp_path), tmp_path)
    probe = 'env | grep "^_guard_" || echo CLEAN'
    for argv in (["/bin/bash", "-a", "-c", probe],):
        completed = _run(argv, guarded_env)
        assert completed.stdout.strip() == "CLEAN", completed.stdout
        assert completed.returncode == 0
    script = tmp_path / "allexport.sh"
    script.write_text(probe + "\n", encoding="utf-8")
    completed = _run(["/bin/bash", "-a", str(script)], guarded_env)
    assert completed.stdout.strip() == "CLEAN", completed.stdout


@guard_platform
def test_hook_keeps_the_literal_startup_path_when_home_is_unset(tmp_path: Path) -> None:
    """``~`` must stay literal without HOME: bash resolves it via the password db."""

    provider_env = _provider_env(tmp_path)
    del provider_env["HOME"]
    for env in (provider_env, _guarded(provider_env, tmp_path)):
        completed = _run(["/bin/bash", "-c", 'printf "%s" "$BASH_ENV"'], env)
        assert completed.stdout == "~/.bashrc"
        # ``${HOME:-}/...`` would have produced a root-level ``/.bashrc``.
        assert not completed.stdout.startswith("/")


@guard_platform
def test_hook_keeps_a_lookalike_user_startup_file(tmp_path: Path) -> None:
    """A user file in a ``shell_signal_guard/hook-*`` path is not a generated hook.

    ``is_guard_hook`` requires the generator's marker in the first line, and the
    hook has to apply the same rule: otherwise it silently drops a startup file
    the unguarded shell would have sourced.
    """

    project = tmp_path / "myproj" / "shell_signal_guard"
    project.mkdir(parents=True)
    user_file = project / "hook-custom.sh"
    user_file.write_text("export USER_FILE=1\n", encoding="utf-8")
    provider_env = _provider_env(tmp_path, BASH_ENV=str(user_file))
    guarded = _run(
        ["/bin/bash", "-c", 'echo "USER_FILE=${USER_FILE:-MISSING} BASH_ENV=$BASH_ENV"'],
        _guarded(provider_env, tmp_path),
    )
    assert guarded.stdout == f"USER_FILE=1 BASH_ENV={user_file}\n"


@guard_platform
def test_a_startup_file_does_not_see_the_hooks_scratch_variables(tmp_path: Path) -> None:
    """Under ``-a`` the startup file must not hand ``_guard_*`` to its children.

    The hook's first assignments run while ``-a`` is still on, so they are
    exported; the hook has to un-export them *before* it sources anything.
    """

    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home" / ".bashrc").write_text(
        "echo \"IN_RC:$(env | grep -o '^_guard_[a-z]*' | sort | tr '\\n' ',')\"\n",
        encoding="utf-8",
    )
    script = tmp_path / "launcher.sh"
    script.write_text("echo RC_DONE\n", encoding="utf-8")
    guarded = _run(["/bin/bash", "-a", str(script)], _guarded(_provider_env(tmp_path), tmp_path))
    assert "IN_RC:\n" in guarded.stdout, guarded.stdout
    assert "RC_DONE" in guarded.stdout


@guard_platform
def test_launcher_script_expands_an_explicit_tilde_bash_env(tmp_path: Path) -> None:
    """A user ``BASH_ENV=~/env.sh`` must still apply inside a launcher script.

    The tilde expansion has to happen before the non-``-c`` branch returns,
    otherwise ``[ -f "~/env.sh" ]`` is false and the file is silently skipped.
    """

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "my_env.sh").write_text("export OUTER=FROM_TILDE\n", encoding="utf-8")
    script = tmp_path / "launcher.sh"
    script.write_text('echo "OUTER=${OUTER:-MISSING}"\n', encoding="utf-8")
    provider_env = _provider_env(tmp_path, BASH_ENV="~/my_env.sh")
    guarded = _run(["/bin/bash", str(script)], _guarded(provider_env, tmp_path))
    unguarded = _run(["/bin/bash", str(script)], provider_env)
    assert guarded.stdout == unguarded.stdout == "OUTER=FROM_TILDE\n"


@guard_platform
def test_fail_open_hands_the_startup_file_its_own_bash_env(tmp_path: Path) -> None:
    """The escape hatch must not overwrite a ``BASH_ENV`` the startup file sets."""

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / ".bashrc").write_text(
        'echo "RC=$BASH_ENV"\nexport BASH_ENV=/from/bashrc\n', encoding="utf-8"
    )
    provider_env = _provider_env(tmp_path)
    guarded_env = _guarded(provider_env, tmp_path)
    guarded_env[guard.DISABLE_ENV] = "1"
    command = 'echo "CMD=$BASH_ENV"'
    guarded = _run(["/bin/bash", "-c", command], guarded_env)
    unguarded = _run(["/bin/bash", "-c", command], provider_env)
    assert guarded.stdout == unguarded.stdout == "RC=~/.bashrc\nCMD=/from/bashrc\n"


@guard_platform
def test_hook_without_the_enable_flag_fails_open(tmp_path: Path) -> None:
    """A stray ``BASH_ENV`` naming the hook must not guard anything by itself."""

    provider_env = _provider_env(tmp_path)
    hook = Path(str(guard.hook_path(provider_env, tmp_path / "rt")))
    stray = dict(provider_env)
    stray.update(
        {
            "BASH_ENV": str(hook),
            guard.PYTHON_ENV: sys.executable,
            guard.ENTRY_ENV: guard.entry_path(),
            guard.DEFAULT_OUTER_ENV: guard.DEFAULT_BASH_ENV["antigravity"],
        }
    )
    completed = _run(
        ["/bin/bash", "-c", f'printf "%s|%s" "${{{guard.ACTIVE_ENV}:-}}" "$BASH_ENV"'], stray
    )
    assert completed.returncode == 0
    assert completed.stdout == "|~/.bashrc"


@guard_platform
def test_escape_hatch_accepts_surrounding_whitespace(tmp_path: Path) -> None:
    """``disabled()`` strips whitespace, so the hook must strip it too."""

    guarded_env = _guarded(_provider_env(tmp_path), tmp_path)
    guarded_env[guard.DISABLE_ENV] = " 1 "
    completed = _run(["/bin/bash", "-c", f'printf "%s" "${{{guard.ACTIVE_ENV}:-}}"'], guarded_env)
    assert completed.stdout == ""


def test_scrub_restores_a_wrapped_user_startup_file(tmp_path: Path) -> None:
    """Declining the overlay must not throw away the provider's own ``BASH_ENV``."""

    outer = str(tmp_path / "user_env.sh")
    provider_env = {"PATH": "/usr/bin:/bin", "BASH_ENV": outer}
    env = dict(provider_env)
    assert guard.apply(env, "antigravity", provider_env, runtime_home=tmp_path / "rt")
    assert env[guard.OUTER_BASH_ENV] == outer
    assert env["BASH_ENV"] != outer
    # A provider the guard does not support gets its own startup file back.
    assert guard.apply(env, "claude") is False
    assert env["BASH_ENV"] == outer
    assert guard.OUTER_BASH_ENV not in env
    assert not any(name in env for name in guard.GUARD_ENV_NAMES)


def test_is_guard_hook_rejects_a_lookalike_user_file(tmp_path: Path) -> None:
    """Only a content-addressed file with our header counts as a generated hook."""

    project = tmp_path / "myproj" / "shell_signal_guard"
    project.mkdir(parents=True)
    lookalike = project / "hook-custom.sh"
    lookalike.write_text("export USER_FILE=1\n", encoding="utf-8")
    assert guard.is_guard_hook(str(lookalike)) is False
    # Right shape, wrong content: a user file that happens to use a digest name.
    fake = project / f"hook-{'0' * 12}.sh"
    fake.write_text("export USER_FILE=1\n", encoding="utf-8")
    assert guard.is_guard_hook(str(fake)) is False
    # A real (stale) hook is recognized by its header even from another build.
    stale = project / f"hook-{'a' * 12}.sh"
    stale.write_text(guard._HOOK_HEADER + "\n# stale\n", encoding="utf-8")
    assert guard.is_guard_hook(str(stale)) is True
    assert guard.is_guard_hook(str(guard.hook_path({"CLAUDE_HUB_HOME": str(tmp_path)}))) is True


def test_declining_the_overlay_keeps_a_lookalike_user_file(tmp_path: Path) -> None:
    """The same check through ``apply``: a user file must survive the decline."""

    project = tmp_path / "myproj" / "shell_signal_guard"
    project.mkdir(parents=True)
    lookalike = project / "hook-custom.sh"
    lookalike.write_text("export USER_FILE=1\n", encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin", "BASH_ENV": str(lookalike)}
    assert guard.apply(env, "claude") is False
    assert env["BASH_ENV"] == str(lookalike)


@guard_platform
def test_exec_fallback_keeps_the_callers_blocked_signals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pre-guard fallback must not clear a signal the caller had blocked."""

    observed: Dict[str, Any] = {}

    def refuse_to_spawn(*args: Any, **kwargs: Any) -> int:
        raise OSError("spawn unavailable")

    def stop_at_exec(path: str, argv: List[str]) -> Any:
        # Query the mask without changing it, then leave ``run`` via SystemExit.
        observed["mask"] = signal.pthread_sigmask(signal.SIG_BLOCK, set())
        raise SystemExit(0)

    saved_handlers = {sig: signal.getsignal(sig) for sig in guard._RESET_SIGNALS}
    monkeypatch.setattr(guard, "_spawn", refuse_to_spawn)
    monkeypatch.setattr(guard.os, "execv", stop_at_exec)
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
    try:
        with pytest.raises(SystemExit):
            guard.run("/bin/bash", "echo HELLO")
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        for sig, handler in saved_handlers.items():
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass
    assert signal.SIGUSR1 in observed["mask"]


def test_exec_fallback_uses_a_posix_only_argv_for_bin_sh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/bin/sh`` is dash on Linux and rejects ``-o pipefail`` with exit 2."""

    calls: List[tuple[str, List[str]]] = []

    def execv(path: str, argv: List[str]) -> Any:
        calls.append((path, list(argv)))
        if len(calls) == 1:
            raise OSError("no such shell")
        raise SystemExit(0)

    saved_handlers = {sig: signal.getsignal(sig) for sig in guard._RESET_SIGNALS}
    monkeypatch.setattr(guard.os, "execv", execv)
    try:
        with pytest.raises(SystemExit):
            guard._exec_unwrapped(
                "/nonexistent/bash", "echo HELLO", flags=["-o", "pipefail"], arg0="bash"
            )
    finally:
        for sig, handler in saved_handlers.items():
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass
    assert calls[0][0] == "/nonexistent/bash"
    fallback_path, fallback_argv = calls[1]
    assert fallback_path == "/bin/sh"
    assert fallback_argv == ["/bin/sh", "-c", "echo HELLO", "bash"]


@guard_platform
def test_direct_run_keeps_extra_out_of_the_name_slot(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """``extra`` are ``$1..$n``; without ``arg0`` the shell path is ``$0``."""

    assert guard.run("/bin/bash", 'printf "%s|%s|%s" "$0" "$1" "$2"', extra=["a", "b"]) == 0
    assert capfd.readouterr().out == "/bin/bash|a|b"
    # The hook always passes ``--arg0``, so that shape must stay exact too.
    command = 'printf "%s|%s" "$0" "$1"'
    assert guard.run("/bin/bash", command, arg0="myname", extra=["a"]) == 0
    assert capfd.readouterr().out == "myname|a"


# ── third review round: signalled exit, terminal handover, cancellation ─────


def _guard_argv(command: str) -> List[str]:
    """Invoke the supervisor exactly as the generated hook does."""

    return [
        sys.executable,
        "-I",
        "-S",
        guard.entry_path(),
        "--shell",
        "/bin/bash",
        "--flags",
        "",
        "--arg0",
        "bash",
        "--command",
        command,
        "--",
    ]


def _run_in_pty(argv: List[str], env: Dict[str, str]) -> tuple[int, bool]:
    """Run ``argv`` owning a real controlling terminal; report fg restoration."""

    fcntl = pytest.importorskip("fcntl")
    termios = pytest.importorskip("termios")
    out_r, out_w = os.pipe()
    master, slave = os.openpty()
    drain = os.fork()
    if drain == 0:  # keep the master open so the slave never returns EIO
        os.close(slave)
        os.close(out_r)
        os.close(out_w)
        try:
            while os.read(master, 4096):
                pass
        except OSError:
            pass
        os._exit(0)
    driver = os.fork()
    if driver == 0:
        os.close(master)
        os.close(out_r)
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
        for fd in (0, 1, 2):
            os.dup2(slave, fd)
        os.close(slave)
        leader = os.getpgrp()
        child = os.fork()
        if child == 0:
            os.execve(argv[0], argv, env)
        _, status = os.waitpid(child, 0)
        rc = os.waitstatus_to_exitcode(status)
        after = os.tcgetpgrp(0)
        os.write(out_w, f"{rc} {leader} {after}".encode())
        os._exit(0)
    os.close(slave)
    os.close(master)
    os.close(out_w)
    os.waitpid(driver, 0)
    os.waitpid(drain, 0)
    data = b""
    while True:
        chunk = os.read(out_r, 4096)
        if not chunk:
            break
        data += chunk
    os.close(out_r)
    rc, leader, after = (int(part) for part in data.split())
    return rc, after == leader


@guard_platform
def test_a_signalled_command_hands_the_terminal_back_before_dying(tmp_path: Path) -> None:
    """``_die_by_signal`` never returns, so the restore must happen before it.

    A foreground command killed by ``kill -TERM $$`` used to leave the
    controlling terminal's foreground group pointing at the dead child, which
    makes the caller's next terminal read fail.
    """

    env = _guarded(_provider_env(tmp_path), tmp_path)
    rc, restored = _run_in_pty(_guard_argv("echo FG"), env)
    assert (rc, restored) == (0, True)
    rc, restored = _run_in_pty(_guard_argv("kill -TERM $$"), env)
    assert rc == -signal.SIGTERM
    assert restored is True


@posix_only
def test_die_by_signal_delivers_a_pending_signal_without_a_traceback() -> None:
    """A second Ctrl-C used to arrive as ``KeyboardInterrupt`` while dying.

    Unblocking before installing ``SIG_DFL`` delivers the pending signal to
    Python's own handler, so the tool command's stderr gained a traceback and
    the reported status stopped being a signalled death.
    """

    read_fd, write_fd = os.pipe()
    forked = os.fork()
    if forked == 0:  # pragma: no cover - child only
        os.close(read_fd)
        os.dup2(write_fd, 2)
        os.close(write_fd)
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
        os.kill(os.getpid(), signal.SIGINT)
        guard._die_by_signal(signal.SIGINT)
        os._exit(0)
    os.close(write_fd)
    _, status = os.waitpid(forked, 0)
    data = b""
    while True:
        chunk = os.read(read_fd, 4096)
        if not chunk:
            break
        data += chunk
    os.close(read_fd)
    assert os.waitstatus_to_exitcode(status) == -signal.SIGINT
    assert data == b""


@guard_platform
def test_forwarded_cancel_drains_a_trapping_grandchild(tmp_path: Path) -> None:
    """A provider cancel must not leave a TERM-ignoring grandchild behind.

    The leader dies on the forwarded signal within milliseconds; the drain has
    to keep polling the group and escalate, or the cancelled tool call keeps
    running.
    """

    env = _guard_env(tmp_path)
    pidfile = tmp_path / "grandchild.pid"
    command = f"( trap '' TERM; echo $BASHPID > {pidfile}; exec sleep 120 ) & wait"
    provider = _forwarding_provider(tmp_path, env, command)
    try:
        assert _wait_for(lambda: _read_pid(pidfile) is not None)
        grandchild = _read_pid(pidfile)
        assert grandchild is not None
        provider.send_signal(signal.SIGTERM)
        assert _wait_for(lambda: not _alive(grandchild), timeout=20.0)
        assert provider.wait(timeout=20) == 128 + signal.SIGTERM
        log = _guard_log(tmp_path)
        assert "forwarding to group" in log
        assert "survived forwarded" in log
    finally:
        if provider.poll() is None:
            provider.kill()


@posix_only
def test_drain_group_shares_an_already_running_budget() -> None:
    """A cancellation forwarded before the provider died must not reset grace."""

    leader = os.fork()
    if leader == 0:  # pragma: no cover - child only
        os.setpgrp()
        if os.fork() == 0:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            time.sleep(120)
            os._exit(0)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(120)
        os._exit(0)
    try:
        time.sleep(0.2)
        started = time.monotonic()
        guard._drain_group(leader, signal.SIGTERM, time.monotonic() + 0.3)
        elapsed = time.monotonic() - started
        # Sharing the budget means ~0.3s; a fresh 2s window means ~2.0s.
        assert elapsed < 1.5, elapsed
        assert not _alive(leader)
    finally:
        try:
            os.killpg(leader, signal.SIGKILL)
        except OSError:
            pass
        try:
            os.waitpid(leader, 0)
        except ChildProcessError:
            pass


@posix_only
@pytest.mark.asyncio
async def test_terminate_subprocess_clears_the_guard_flag(tmp_path: Path) -> None:
    """Rollover aborts call ``_terminate_subprocess`` directly, so it clears too."""

    logger = _RecordingLogger()
    transport = _Transport(_managed_session(AgentType.ANTIGRAVITY), logger)
    process = await transport._spawn_subprocess(["/bin/bash", "-c", "sleep 30"], env=None)
    pgid = transport._process_group
    transport._shell_signal_guard_active = True
    await transport._terminate_subprocess(process, pgid)
    assert transport._shell_signal_guard_active is False


@guard_platform
def test_a_nested_guarded_shell_keeps_its_own_options(tmp_path: Path) -> None:
    """The active-marker early return must hand ``-x``/``-a`` back to the shell.

    A nested guarded shell (the command starts another ``bash``) skips the hook,
    but it must not lose the options it was started with just because the hook
    turned them off for its own work.
    """

    nested = _guarded(_provider_env(tmp_path), tmp_path)
    nested[guard.ACTIVE_ENV] = "1"
    traced = _run(["/bin/bash", "-x", "-c", "echo hi"], nested)
    assert traced.stdout == "hi\n"
    assert traced.stderr == "+ echo hi\n"
    allexport = _run(["/bin/bash", "-a", "-c", 'env | grep "^_guard_" || echo CLEAN'], nested)
    assert allexport.stdout == "CLEAN\n"


def test_is_guard_hook_does_not_open_a_non_regular_file(tmp_path: Path) -> None:
    """A FIFO with a hook-shaped name must not block the spawn path."""

    fifo = tmp_path / f"hook-{'b' * 12}.sh"
    os.mkfifo(fifo)
    started = time.monotonic()
    assert guard.is_guard_hook(str(fifo)) is False
    assert time.monotonic() - started < 1.0


def _run_entry(
    arguments: List[str], env: Dict[str, str], *, blocked: Optional[int] = None
) -> subprocess.CompletedProcess[str]:
    """Run the guard entry point the way the hook execs it."""

    argv = [str(guard.entry_path()), *arguments]
    if blocked is None:
        return subprocess.run(
            [sys.executable, "-I", "-S", *argv],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    # Block a signal *before* the interpreter starts the entry point, the way a
    # parent that masked it would.
    prelude = (
        "import os, signal, sys\n"
        f"signal.pthread_sigmask(signal.SIG_BLOCK, {{{blocked}}})\n"
        "os.execve(sys.executable, [sys.executable, '-I', '-S', *sys.argv[1:]], os.environ)\n"
    )
    return subprocess.run(
        [sys.executable, "-c", prelude, *argv],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_a_missing_shell_falls_back_to_a_posix_shell_without_options() -> None:
    """``/bin/sh`` may be dash, which exits 2 on the bash-only ``-o pipefail``."""

    completed = _run_entry(
        [
            "--shell",
            "/nonexistent/bash",
            "--flags",
            "-o pipefail -x",
            "--arg0",
            "bash",
            "--command",
            "echo HELLO",
            "--",
        ],
        {**os.environ, guard.ENABLE_ENV: "1"},
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "HELLO\n"


def test_the_disabled_path_leaves_a_caller_blocked_signal_alone() -> None:
    """Nothing has been blocked at that point, so the caller's mask must survive."""

    completed = _run_entry(
        [
            "--shell",
            "/bin/bash",
            "--arg0",
            "bash",
            "--command",
            "grep SigBlk /proc/self/status",
            "--",
        ],
        {**os.environ, guard.ENABLE_ENV: "1", guard.DISABLE_ENV: "1"},
        blocked=int(signal.SIGUSR1),
    )
    assert completed.returncode == 0, completed.stderr
    assert "0000000000000200" in completed.stdout, completed.stdout
