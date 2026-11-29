"""Restart requests are scoped to the running instance and never execute shell input."""

import os
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from httpx import AsyncClient

from .conftest import E2E_TIMEOUT_SCALE, scale_timeout


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _write_health_server(tmp_path):
    server = tmp_path / "server.py"
    server.write_text("""
import http.server, json, os
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"status": "healthy", "instance_id": os.environ["CLAUDE_HUB_INSTANCE_ID"]}).encode())
    def log_message(self, *args): pass
http.server.HTTPServer(("127.0.0.1", int(os.environ["TEST_PORT"])), Handler).serve_forever()
""")
    return server


@pytest.mark.asyncio
async def test_unmanaged_server_reports_restart_unavailable(client: AsyncClient, monkeypatch):
    monkeypatch.delenv("CLAUDE_HUB_LAUNCHER_ID", raising=False)
    response = await client.get("/api/system/restart")
    assert response.status_code == 200
    assert response.json()["available"] is False
    assert response.json()["instance_id"]


@pytest.mark.asyncio
async def test_restart_requires_header_and_current_instance(
    client: AsyncClient, monkeypatch, tmp_path
):
    from claude_hub.services import service_restart as restart

    store = restart.RestartStore(tmp_path)
    launcher_id = str(uuid4())
    store.initialize(launcher_id)
    monkeypatch.setenv("CLAUDE_HUB_LAUNCHER_ID", launcher_id)
    monkeypatch.setattr(restart, "get_store", lambda: store)
    payload = {"instance_id": restart.INSTANCE_ID, "request_id": str(uuid4())}
    assert (await client.post("/api/system/restart", json=payload)).status_code == 403
    headers = {"X-Claude-Hub-Restart": "1"}
    stale = await client.post(
        "/api/system/restart", json={**payload, "instance_id": "old"}, headers=headers
    )
    assert stale.status_code == 409
    accepted = await client.post("/api/system/restart", json=payload, headers=headers)
    assert accepted.status_code == 202
    assert accepted.json()["operation"]["status"] == "preparing"
    # A lost response / concurrent click must not queue a second restart.
    again = await client.post(
        "/api/system/restart", json={**payload, "request_id": str(uuid4())}, headers=headers
    )
    assert again.json()["operation"]["id"] == payload["request_id"]
    assert store.read()["launcher_pid"] == os.getpid()


@pytest.mark.asyncio
async def test_restart_rejects_unmanaged_server(client: AsyncClient, monkeypatch):
    monkeypatch.delenv("CLAUDE_HUB_LAUNCHER_ID", raising=False)
    state = (await client.get("/api/system/restart")).json()
    response = await client.post(
        "/api/system/restart",
        json={"instance_id": state["instance_id"], "request_id": str(uuid4())},
        headers={"X-Claude-Hub-Restart": "1"},
    )
    assert response.status_code == 503


async def test_continuation_choice_is_idempotent_with_restart_request(
    client: AsyncClient, monkeypatch, tmp_path
):
    from claude_hub.services import service_restart as restart

    store = restart.RestartStore(tmp_path)
    store.initialize("choice-launcher")
    monkeypatch.setenv("CLAUDE_HUB_LAUNCHER_ID", "choice-launcher")
    monkeypatch.setattr(restart, "get_store", lambda: store)
    body = {
        "instance_id": restart.INSTANCE_ID,
        "request_id": str(uuid4()),
        "resume_running_chats": True,
    }
    headers = {"X-Claude-Hub-Restart": "1"}
    accepted = await client.post("/api/system/restart", json=body, headers=headers)
    assert accepted.status_code == 202
    assert accepted.json()["operation"]["resume_running_chats"] is True
    retry = await client.post(
        "/api/system/restart", json={**body, "resume_running_chats": False}, headers=headers
    )
    assert retry.json()["operation"]["resume_running_chats"] is True


def test_launcher_replaces_only_its_child_and_checks_new_identity(tmp_path, capsys):
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    port = _free_port()
    # A tiny real HTTP child makes shutdown, port release, and instance
    # identity observable without booting tmux or workspace orchestration.
    server = _write_health_server(tmp_path)
    store = RestartStore(tmp_path)
    launcher = ServiceLauncher(
        store,
        [sys.executable, str(server)],
        f"http://127.0.0.1:{port}/health",
        env={**os.environ, "TEST_PORT": str(port)},
        startup_timeout=5,
    )
    store.initialize(launcher.launcher_id)
    try:
        launcher.start_backend()
        launcher.wait_healthy()
        old_child = launcher.child
        old_id = launcher.instance_id
        with store.locked() as state:
            state["operation"] = {"id": "test", "instance_id": old_id, "status": "preparing"}
        launcher.restart()
        output = capsys.readouterr().out
        assert "Restart: preparation completed in " in output
        assert "; backend stopped in " in output
        assert old_child.poll() is not None
        assert launcher.child.poll() is None
        assert launcher.instance_id != old_id
        assert store.read()["operation"]["status"] == "succeeded"
        # A response from another process must not count as recovery.
        launcher.instance_id = "wrong-instance"
        assert launcher.is_healthy() is False
    finally:
        launcher.stop_backend()


def test_concurrent_requests_share_one_operation_and_completed_retry_is_idempotent(
    tmp_path, monkeypatch
):
    from claude_hub.services import service_restart as restart

    store = restart.RestartStore(tmp_path)
    store.initialize("launcher")
    monkeypatch.setenv("CLAUDE_HUB_LAUNCHER_ID", "launcher")
    monkeypatch.setattr(restart, "get_store", lambda: store)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _: restart.request_restart(restart.INSTANCE_ID, str(uuid4())), range(20)
            )
        )
    ids = {result["operation"]["id"] for result in results}
    assert len(ids) == 1
    store.update_operation("succeeded", "Back online")
    # A response retry from the old page cannot restart the new process again.
    result = restart.request_restart("previous-instance", ids.pop())
    assert result["operation"]["status"] == "succeeded"


def test_launcher_start_failure_is_recorded_without_retry(tmp_path):
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    store = RestartStore(tmp_path)
    launcher = ServiceLauncher(
        store, [str(tmp_path / "missing-program")], "http://127.0.0.1:1/health"
    )
    store.initialize(launcher.launcher_id)
    with store.locked() as state:
        state["operation"] = {"id": "failure", "status": "preparing"}
    launcher.restart()
    assert store.read()["operation"]["status"] == "failed"
    assert launcher.child is None


def test_launcher_synchronizes_dependencies_before_replacing_child(tmp_path):
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    port = _free_port()
    server = _write_health_server(tmp_path)
    marker = tmp_path / "dependencies-synchronized"
    synchronize = tmp_path / "synchronize.py"
    synchronize.write_text("""
import json, os, urllib.request
from pathlib import Path
with urllib.request.urlopen(os.environ["TEST_HEALTH_URL"], timeout=1) as response:
    health = json.load(response)
assert health["instance_id"] == os.environ["EXPECTED_INSTANCE_ID"]
Path("dependencies-synchronized").write_text("ready")
""")
    store = RestartStore(tmp_path)
    launcher = ServiceLauncher(
        store,
        [sys.executable, str(server)],
        f"http://127.0.0.1:{port}/health",
        env={
            **os.environ,
            "TEST_PORT": str(port),
            "TEST_HEALTH_URL": f"http://127.0.0.1:{port}/health",
        },
        startup_timeout=5,
        dependency_sync_command=[sys.executable, str(synchronize)],
        dependency_sync_cwd=tmp_path,
    )
    store.initialize(launcher.launcher_id)
    try:
        launcher.start_backend()
        launcher.wait_healthy()
        old_child = launcher.child
        old_id = launcher.instance_id
        launcher.env["EXPECTED_INSTANCE_ID"] = old_id
        with store.locked() as state:
            state["operation"] = {"id": "sync", "instance_id": old_id, "status": "preparing"}

        launcher.restart()

        assert marker.read_text() == "ready"
        assert old_child.poll() is not None
        assert launcher.child.poll() is None
        assert launcher.instance_id != old_id
        assert store.read()["operation"]["status"] == "succeeded"
    finally:
        launcher.stop_backend()


def test_launcher_builds_and_promotes_frontend_before_replacing_child(tmp_path):
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    port = _free_port()
    server = _write_health_server(tmp_path)
    frontend = tmp_path / "frontend"
    dist = frontend / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("old frontend")
    build = tmp_path / "build_frontend.py"
    build.write_text("""
import json, os, urllib.request
from pathlib import Path
with urllib.request.urlopen(os.environ["TEST_HEALTH_URL"], timeout=1) as response:
    health = json.load(response)
assert health["instance_id"] == os.environ["EXPECTED_INSTANCE_ID"]
out_dir = Path(os.environ["CLAUDE_HUB_FRONTEND_OUT_DIR"])
out_dir.mkdir(parents=True, exist_ok=True)
(out_dir / "index.html").write_text("new frontend")
(out_dir / "asset.js").write_text("new asset")
""")
    store = RestartStore(tmp_path)
    launcher = ServiceLauncher(
        store,
        [sys.executable, str(server)],
        f"http://127.0.0.1:{port}/health",
        env={
            **os.environ,
            "TEST_PORT": str(port),
            "TEST_HEALTH_URL": f"http://127.0.0.1:{port}/health",
        },
        startup_timeout=5,
        frontend_build_command=[sys.executable, str(build)],
        frontend_build_cwd=frontend,
        frontend_dist_directory=dist,
    )
    store.initialize(launcher.launcher_id)
    try:
        launcher.start_backend()
        launcher.wait_healthy()
        old_child = launcher.child
        old_id = launcher.instance_id
        launcher.env["EXPECTED_INSTANCE_ID"] = old_id
        original_stop_backend = launcher.stop_backend
        first_stop = True

        def stop_backend():
            nonlocal first_stop
            if first_stop:
                first_stop = False
                assert (dist / "index.html").read_text() == "old frontend"
                assert launcher.is_healthy() is True
            original_stop_backend()

        launcher.stop_backend = stop_backend
        with store.locked() as state:
            state["operation"] = {
                "id": "frontend-build",
                "instance_id": old_id,
                "status": "preparing",
            }

        launcher.restart()

        assert (dist / "index.html").read_text() == "new frontend"
        assert (dist / "asset.js").read_text() == "new asset"
        assert old_child.poll() is not None
        assert launcher.child.poll() is None
        assert launcher.instance_id != old_id
        assert store.read()["operation"]["status"] == "succeeded"
        assert not list(frontend.glob(".claude-hub-build-*"))
        assert not list(frontend.glob(".claude-hub-dist-*"))
    finally:
        launcher.stop_backend()


def test_frontend_build_failure_keeps_current_backend_and_dist(tmp_path):
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    port = _free_port()
    server = _write_health_server(tmp_path)
    frontend = tmp_path / "frontend"
    dist = frontend / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("old frontend")
    fail_build = tmp_path / "fail_build.py"
    fail_build.write_text("""
import os, sys
from pathlib import Path
out_dir = Path(os.environ["CLAUDE_HUB_FRONTEND_OUT_DIR"])
out_dir.mkdir(parents=True, exist_ok=True)
(out_dir / "partial.js").write_text("partial")
print("type check failed", file=sys.stderr)
raise SystemExit(9)
""")
    store = RestartStore(tmp_path)
    launcher = ServiceLauncher(
        store,
        [sys.executable, str(server)],
        f"http://127.0.0.1:{port}/health",
        env={**os.environ, "TEST_PORT": str(port)},
        startup_timeout=5,
        frontend_build_command=[sys.executable, str(fail_build)],
        frontend_build_cwd=frontend,
        frontend_dist_directory=dist,
    )
    store.initialize(launcher.launcher_id)
    try:
        launcher.start_backend()
        launcher.wait_healthy()
        old_child = launcher.child
        old_id = launcher.instance_id
        with store.locked() as state:
            state["operation"] = {
                "id": "frontend-build-failure",
                "instance_id": old_id,
                "status": "preparing",
            }

        launcher.restart()

        operation = store.read()["operation"]
        assert operation["status"] == "failed"
        assert operation["message"] == (
            "Frontend build failed (exit 9). Run `pnpm build` from frontend and try again."
        )
        assert launcher.child is old_child
        assert launcher.child.poll() is None
        assert launcher.instance_id == old_id
        assert launcher.is_healthy() is True
        assert (dist / "index.html").read_text() == "old frontend"
        assert not list(frontend.glob(".claude-hub-build-*"))
    finally:
        launcher.stop_backend()


def test_frontend_promotion_failure_restores_dist_and_backend(tmp_path, monkeypatch):
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    port = _free_port()
    server = _write_health_server(tmp_path)
    frontend = tmp_path / "frontend"
    dist = frontend / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("old frontend")
    build = tmp_path / "build_frontend.py"
    build.write_text("""
import os
from pathlib import Path
out_dir = Path(os.environ["CLAUDE_HUB_FRONTEND_OUT_DIR"])
(out_dir / "index.html").write_text("new frontend")
""")
    store = RestartStore(tmp_path)
    launcher = ServiceLauncher(
        store,
        [sys.executable, str(server)],
        f"http://127.0.0.1:{port}/health",
        env={**os.environ, "TEST_PORT": str(port)},
        startup_timeout=5,
        frontend_build_command=[sys.executable, str(build)],
        frontend_build_cwd=frontend,
        frontend_dist_directory=dist,
    )
    store.initialize(launcher.launcher_id)
    try:
        launcher.start_backend()
        launcher.wait_healthy()
        old_child = launcher.child
        old_id = launcher.instance_id
        original_replace = type(dist).replace

        def fail_candidate_promotion(path, target):
            if path.name.startswith(".claude-hub-build-"):
                raise OSError("simulated promotion failure")
            return original_replace(path, target)

        monkeypatch.setattr(type(dist), "replace", fail_candidate_promotion)
        with store.locked() as state:
            state["operation"] = {
                "id": "frontend-promotion-failure",
                "instance_id": old_id,
                "status": "preparing",
            }

        launcher.restart()

        operation = store.read()["operation"]
        assert operation["status"] == "failed"
        assert operation["message"] == (
            "Frontend build promotion failed. The previous frontend was restored."
        )
        assert old_child.poll() is not None
        assert launcher.child.poll() is None
        assert launcher.instance_id != old_id
        assert launcher.is_healthy() is True
        assert (dist / "index.html").read_text() == "old frontend"
        assert not list(frontend.glob(".claude-hub-build-*"))
        assert not list(frontend.glob(".claude-hub-dist-*"))
    finally:
        launcher.stop_backend()


def test_frontend_backup_rename_failure_restores_backend(tmp_path, monkeypatch):
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    port = _free_port()
    server = _write_health_server(tmp_path)
    frontend = tmp_path / "frontend"
    dist = frontend / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("old frontend")
    build = tmp_path / "build_frontend.py"
    build.write_text("""
import os
from pathlib import Path
out_dir = Path(os.environ["CLAUDE_HUB_FRONTEND_OUT_DIR"])
(out_dir / "index.html").write_text("new frontend")
""")
    store = RestartStore(tmp_path)
    launcher = ServiceLauncher(
        store,
        [sys.executable, str(server)],
        f"http://127.0.0.1:{port}/health",
        env={**os.environ, "TEST_PORT": str(port)},
        startup_timeout=5,
        frontend_build_command=[sys.executable, str(build)],
        frontend_build_cwd=frontend,
        frontend_dist_directory=dist,
    )
    store.initialize(launcher.launcher_id)
    try:
        launcher.start_backend()
        launcher.wait_healthy()
        old_child = launcher.child
        old_id = launcher.instance_id
        original_replace = type(dist).replace

        def fail_backup_rename(path, target):
            if path == dist and target.name.startswith(".claude-hub-dist-"):
                raise OSError("simulated backup rename failure")
            return original_replace(path, target)

        monkeypatch.setattr(type(dist), "replace", fail_backup_rename)
        with store.locked() as state:
            state["operation"] = {
                "id": "frontend-backup-failure",
                "instance_id": old_id,
                "status": "preparing",
            }

        launcher.restart()

        operation = store.read()["operation"]
        assert operation["status"] == "failed"
        assert operation["message"].startswith("Frontend build promotion failed.")
        assert old_child.poll() is not None
        assert launcher.child.poll() is None
        assert launcher.instance_id != old_id
        assert launcher.is_healthy() is True
        assert (dist / "index.html").read_text() == "old frontend"
        assert not list(frontend.glob(".claude-hub-build-*"))
        assert not list(frontend.glob(".claude-hub-dist-*"))
    finally:
        launcher.stop_backend()


@pytest.mark.parametrize("interrupt_point", ["after-backup", "before-candidate"])
def test_frontend_promotion_interrupt_restores_dist_and_cleans_candidate(
    tmp_path, monkeypatch, interrupt_point
):
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    frontend = tmp_path / "frontend"
    dist = frontend / "dist"
    candidate = frontend / ".claude-hub-build-test"
    dist.mkdir(parents=True)
    candidate.mkdir()
    (dist / "index.html").write_text("old frontend")
    (candidate / "index.html").write_text("new frontend")
    launcher = ServiceLauncher(
        RestartStore(tmp_path),
        [sys.executable, "-c", "raise SystemExit"],
        "http://127.0.0.1:1/health",
        frontend_build_command=[sys.executable, "-c", "raise SystemExit"],
        frontend_build_cwd=frontend,
        frontend_dist_directory=dist,
    )
    original_replace = type(dist).replace

    def interrupt_promotion(path, target):
        if interrupt_point == "after-backup" and path == dist:
            original_replace(path, target)
            raise KeyboardInterrupt
        if interrupt_point == "before-candidate" and path == candidate:
            raise KeyboardInterrupt
        return original_replace(path, target)

    monkeypatch.setattr(type(dist), "replace", interrupt_promotion)

    with pytest.raises(KeyboardInterrupt):
        launcher.promote_frontend(candidate)

    assert (dist / "index.html").read_text() == "old frontend"
    assert not candidate.exists()
    assert not list(frontend.glob(".claude-hub-dist-*"))


def test_frontend_build_timeout_keeps_current_backend_and_dist(tmp_path):
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    port = _free_port()
    server = _write_health_server(tmp_path)
    frontend = tmp_path / "frontend"
    dist = frontend / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("old frontend")
    late_marker = tmp_path / "orphaned-build-child"
    timeout_build = tmp_path / "timeout_build.py"
    timeout_build.write_text("""
import os, subprocess, sys, time
subprocess.Popen([
    sys.executable, "-c",
    "import pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "time.sleep(1.5); pathlib.Path(r'"
    + os.environ["LATE_MARKER"]
    + "').write_text('orphaned')",
])
time.sleep(60)
""")
    store = RestartStore(tmp_path)
    launcher = ServiceLauncher(
        store,
        [sys.executable, str(server)],
        f"http://127.0.0.1:{port}/health",
        env={**os.environ, "TEST_PORT": str(port), "LATE_MARKER": str(late_marker)},
        startup_timeout=5,
        frontend_build_command=[sys.executable, str(timeout_build)],
        frontend_build_cwd=frontend,
        frontend_dist_directory=dist,
        frontend_build_timeout=0.1,
    )
    store.initialize(launcher.launcher_id)
    try:
        launcher.start_backend()
        launcher.wait_healthy()
        old_child = launcher.child
        old_id = launcher.instance_id
        with store.locked() as state:
            state["operation"] = {
                "id": "frontend-build-timeout",
                "instance_id": old_id,
                "status": "preparing",
            }

        launcher.restart()

        operation = store.read()["operation"]
        assert operation["status"] == "failed"
        assert operation["message"] == (
            "Frontend build timed out. Run `pnpm build` from frontend and try again."
        )
        assert launcher.child is old_child
        assert launcher.child.poll() is None
        assert launcher.instance_id == old_id
        assert launcher.is_healthy() is True
        assert (dist / "index.html").read_text() == "old frontend"
        assert not list(frontend.glob(".claude-hub-build-*"))
        time.sleep(1.7)
        assert not late_marker.exists(), "timed-out build left a child process running"
    finally:
        launcher.stop_backend()


def test_dependency_sync_failure_keeps_current_backend_running(tmp_path):
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    port = _free_port()
    server = _write_health_server(tmp_path)
    fail_sync = tmp_path / "fail_sync.py"
    fail_sync.write_text("import sys; print('lock mismatch', file=sys.stderr); raise SystemExit(7)")
    store = RestartStore(tmp_path)
    launcher = ServiceLauncher(
        store,
        [sys.executable, str(server)],
        f"http://127.0.0.1:{port}/health",
        env={**os.environ, "TEST_PORT": str(port)},
        startup_timeout=5,
        dependency_sync_command=[sys.executable, str(fail_sync)],
        dependency_sync_cwd=tmp_path,
    )
    store.initialize(launcher.launcher_id)
    try:
        launcher.start_backend()
        launcher.wait_healthy()
        old_child = launcher.child
        old_id = launcher.instance_id
        with store.locked() as state:
            state["operation"] = {
                "id": "sync-failure",
                "instance_id": old_id,
                "status": "preparing",
            }

        launcher.restart()

        operation = store.read()["operation"]
        assert operation["status"] == "failed"
        assert operation["message"] == (
            "Backend dependency synchronization failed (exit 7). "
            "Run `uv sync --locked --inexact` from backend and try again."
        )
        assert launcher.child is old_child
        assert launcher.child.poll() is None
        assert launcher.instance_id == old_id
        assert launcher.is_healthy() is True
    finally:
        launcher.stop_backend()


def test_dependency_sync_timeout_keeps_current_backend_running(tmp_path):
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    port = _free_port()
    server = _write_health_server(tmp_path)
    store = RestartStore(tmp_path)
    launcher = ServiceLauncher(
        store,
        [sys.executable, str(server)],
        f"http://127.0.0.1:{port}/health",
        env={**os.environ, "TEST_PORT": str(port)},
        startup_timeout=5,
        dependency_sync_command=[sys.executable, "-c", "import time; time.sleep(60)"],
        dependency_sync_cwd=tmp_path,
        dependency_sync_timeout=0.01,
    )
    store.initialize(launcher.launcher_id)
    try:
        launcher.start_backend()
        launcher.wait_healthy()
        old_child = launcher.child
        old_id = launcher.instance_id
        with store.locked() as state:
            state["operation"] = {"id": "sync-timeout", "status": "preparing"}

        launcher.restart()

        operation = store.read()["operation"]
        assert operation["status"] == "failed"
        assert operation["message"] == (
            "Backend dependency synchronization timed out. "
            "Run `uv sync --locked --inexact` from backend and try again."
        )
        assert launcher.child is old_child
        assert launcher.child.poll() is None
        assert launcher.instance_id == old_id
        assert launcher.is_healthy() is True
    finally:
        launcher.stop_backend()


def test_launcher_main_wires_backend_sync_and_frontend_build(monkeypatch):
    from claude_hub import maso_probe
    from claude_hub import service_launcher as launcher_module

    captured = {}

    class FakeLauncher:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

        def run(self):
            return 0

    monkeypatch.setattr(launcher_module, "ServiceLauncher", FakeLauncher)
    binaries = {"uv": "/opt/bin/uv", "pnpm": "/opt/bin/pnpm"}
    monkeypatch.setattr(launcher_module.shutil, "which", binaries.get)
    monkeypatch.setattr(launcher_module.signal, "signal", lambda *args: None)
    monkeypatch.setattr(maso_probe, "main", lambda argv: captured.update(maso_probe_args=argv))
    monkeypatch.setattr(sys, "argv", ["service-launcher"])
    # This test wires launcher plumbing, not the listen guard; accept the
    # default wildcard bind for the duration of the test.
    monkeypatch.setattr(launcher_module.settings, "allow_insecure_listen", True)

    assert launcher_module.main() == 0
    assert captured["maso_probe_args"] == ["--startup"]
    assert captured["dependency_sync_command"] == [
        "/opt/bin/uv",
        "sync",
        "--locked",
        "--inexact",
    ]
    assert captured["dependency_sync_timeout"] == 20
    assert captured["dependency_sync_cwd"] == (
        tmp_path := launcher_module.Path(launcher_module.__file__).resolve().parents[1]
    )
    assert tmp_path.name == "backend"
    frontend = tmp_path.parent / "frontend"
    assert captured["frontend_build_command"] == ["/opt/bin/pnpm", "build"]
    assert captured["frontend_build_timeout"] == 90
    assert captured["frontend_build_cwd"] == frontend
    assert captured["frontend_dist_directory"] == frontend / "dist"


def _patch_launcher_main_commons(monkeypatch, launcher_module, maso_probe, argv) -> None:
    class FakeLauncher:
        def __init__(self, *args, **kwargs):
            pass

        def run(self):
            return 0

    monkeypatch.setattr(launcher_module, "ServiceLauncher", FakeLauncher)
    monkeypatch.setattr(launcher_module.shutil, "which", lambda name: f"/mock/{name}")
    monkeypatch.setattr(launcher_module.signal, "signal", lambda *args: None)
    monkeypatch.setattr(maso_probe, "main", lambda argv_args: 0)
    monkeypatch.setattr(launcher_module.sys, "argv", argv)


def test_launcher_main_refuses_unauthenticated_wildcard(monkeypatch):
    from claude_hub import maso_probe
    from claude_hub import service_launcher as launcher_module

    _patch_launcher_main_commons(monkeypatch, launcher_module, maso_probe, ["service-launcher"])
    monkeypatch.setattr(launcher_module.settings, "feishu_app_id", None)
    monkeypatch.setattr(launcher_module.settings, "feishu_app_secret", None)
    monkeypatch.setattr(launcher_module.settings, "allow_insecure_listen", False)

    assert launcher_module.main() == 2


def test_launcher_main_allows_unauthenticated_loopback(monkeypatch):
    from claude_hub import maso_probe
    from claude_hub import service_launcher as launcher_module

    _patch_launcher_main_commons(
        monkeypatch,
        launcher_module,
        maso_probe,
        ["service-launcher", "--host", "127.0.0.1"],
    )
    monkeypatch.setattr(launcher_module.settings, "feishu_app_id", None)
    monkeypatch.setattr(launcher_module.settings, "feishu_app_secret", None)
    monkeypatch.setattr(launcher_module.settings, "allow_insecure_listen", False)

    assert launcher_module.main() == 0
    assert launcher_module.os.environ["CLAUDE_HUB_BIND_HOST"] == "127.0.0.1"


def test_new_launcher_marks_unfinished_operation_failed(tmp_path):
    from claude_hub.services.service_restart import RestartStore

    store = RestartStore(tmp_path)
    store.initialize("old")
    with store.locked() as state:
        state["operation"] = {"id": "unfinished", "status": "restarting"}
    store.initialize("new")
    assert store.read()["operation"]["status"] == "failed"


def test_health_probe_uses_matching_loopback_family():
    from claude_hub.service_launcher import health_url

    assert health_url("0.0.0.0", 18174) == "http://127.0.0.1:18174/health"
    assert health_url("::", 18174) == "http://[::1]:18174/health"
    assert health_url("::1", 18174) == "http://[::1]:18174/health"


def test_restart_drains_live_sse_and_runs_lifespan_cleanup(tmp_path):
    """A real open stream must not consume the launcher's 30s kill budget."""
    from claude_hub.service_launcher import ServiceLauncher
    from claude_hub.services.service_restart import RestartStore

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    (tmp_path / "stream_fixture.py").write_text("""
import asyncio, os
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
@asynccontextmanager
async def lifespan(app):
    yield
    Path(os.environ["CLEANUP_MARKER"]).write_text("cleaned")
app = FastAPI(lifespan=lifespan)
@app.get("/health")
async def health():
    return {"status":"healthy", "instance_id":os.environ["CLAUDE_HUB_INSTANCE_ID"]}
@app.get("/events")
async def events():
    async def stream():
        while True:
            yield "data: alive\\n\\n"
            await asyncio.sleep(1)
    return StreamingResponse(stream(), media_type="text/event-stream")
""")
    marker = tmp_path / "cleanup.txt"
    store = RestartStore(tmp_path)
    launcher = ServiceLauncher(
        store,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "stream_fixture:app",
            "--app-dir",
            str(tmp_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        f"http://127.0.0.1:{port}/health",
        env={**os.environ, "CLEANUP_MARKER": str(marker)},
        startup_timeout=10,
    )
    store.initialize(launcher.launcher_id)
    stream = None
    try:
        launcher.start_backend()
        launcher.wait_healthy()
        old_id = launcher.instance_id
        stream = launcher.http.open(f"http://127.0.0.1:{port}/events", timeout=5)
        assert stream.readline().startswith(b"data:")
        with store.locked() as state:
            state["operation"] = {"id": "stream", "instance_id": old_id, "status": "preparing"}
        budget = scale_timeout(10)
        started = time.monotonic()
        launcher.restart()
        elapsed = time.monotonic() - started
        assert marker.exists(), "SIGKILL skipped application shutdown"
        print(
            f"stream restart={elapsed:.2f}s budget={budget:g}s "
            f"scale={E2E_TIMEOUT_SCALE:g} original_10s_met={elapsed < 10}",
            flush=True,
        )
        assert elapsed < budget, (
            f"stream restart took {elapsed:.2f}s; budget={budget:g}s "
            f"base=10s scale={E2E_TIMEOUT_SCALE:g}"
        )
        assert launcher.instance_id != old_id
        assert store.read()["operation"]["status"] == "succeeded"
    finally:
        if stream is not None:
            stream.close()
        launcher.stop_backend()


@pytest.mark.asyncio
async def test_stream_shutdown_flushes_sessions_concurrently_before_returning():
    import asyncio
    from types import SimpleNamespace

    from claude_hub.services.agent_stream.tailer import TailerManager

    manager = TailerManager(lambda _session_id: None)
    entered = set()
    flushed = set()
    all_entered = asyncio.Event()

    async def stop(session_id, *, raise_errors=False):
        assert raise_errors
        entered.add(session_id)
        if len(entered) == 8:
            all_entered.set()
        await asyncio.wait_for(all_entered.wait(), timeout=1)
        flushed.add(session_id)

    from functools import partial

    manager._tailers = {
        str(i): SimpleNamespace(session_id=str(i), stop=partial(stop, str(i))) for i in range(8)
    }
    await manager.stop_all()
    assert flushed == {str(i) for i in range(8)}
    assert manager._tailers == {}


@pytest.mark.asyncio
async def test_wait_stream_events_exits_promptly_when_service_is_restarting(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from claude_hub.api import agent_stream as agent_stream_mod
    from claude_hub.api.routes.agent_stream import observation
    from claude_hub.models import AgentStreamEventPage, StreamCapabilities
    from claude_hub.services import service_restart

    queue: asyncio.Queue = asyncio.Queue()

    class FakeStore:
        async def read_since(self, since, limit=200):
            return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)

    class FakeManager:
        def get_store(self, _ws_id, _sess_id):
            return FakeStore()

        async def subscribe(self, _session):
            return queue

        def unsubscribe(self, _session_id, _queue):
            pass

        def hard_failed(self, _session_id):
            return False

    restarting = False
    monkeypatch.setattr(agent_stream_mod, "_native_input_shutting_down", False)
    monkeypatch.setattr(service_restart, "is_restarting", lambda: restarting)

    async def flip_restarting():
        nonlocal restarting
        await asyncio.sleep(0.05)
        restarting = True

    flipper = asyncio.create_task(flip_restarting())
    started = time.monotonic()
    try:
        result = await observation.wait_stream_events_for(
            session=SimpleNamespace(workspace_id="ws-1", id="sess-1"),
            manager=FakeManager(),
            session_exists=lambda: True,
            payload=observation.AgentStreamWaitRequest(since_sequence=0, timeout_seconds=10.0),
            bindings=SimpleNamespace(),
            capabilities=StreamCapabilities(structured=True, source="native"),
        )
    finally:
        await flipper

    assert time.monotonic() - started < 1.5
    assert result == AgentStreamEventPage(events=[], next_sequence=0, has_more=False)


@pytest.mark.asyncio
async def test_start_all_tabs_batches_session_lookup_when_default_helpers_active(
    monkeypatch, tmp_path
):
    from claude_hub.models import AgentType, ExecutionTarget, SessionKind

    ttyd_mod = sys.modules["claude_hub.services.ttyd_manager"]

    monkeypatch.setattr(ttyd_mod, "_RUNTIME_HOME", tmp_path)
    monkeypatch.setattr(ttyd_mod, "STATE_FILE", tmp_path / "tabs.json")
    monkeypatch.setattr(ttyd_mod, "ORDER_FILE", tmp_path / "tab_order.json")
    monkeypatch.setattr(ttyd_mod, "LAUNCH_ENV_DIR", tmp_path / "launch_env")
    monkeypatch.setattr(ttyd_mod, "_ensure_tmux_server", lambda: True)

    list_created_calls = 0

    async def fake_list_session_created():
        nonlocal list_created_calls
        list_created_calls += 1
        return {"claude-hub-11111111": 100.0}

    def fail_per_tab_has_session(_session_name):
        raise AssertionError("start_all_tabs should use batched _tmux_list_session_created")

    async def fail_per_tab_has_session_async(_session_name):
        raise AssertionError("start_all_tabs should not spawn per-tab has-session")

    monkeypatch.setattr(ttyd_mod, "_tmux_list_session_created", fake_list_session_created)
    monkeypatch.setattr(ttyd_mod, "_DEFAULT_TMUX_LIST_SESSION_CREATED", fake_list_session_created)
    monkeypatch.setattr(ttyd_mod, "_tmux_session_exists", fail_per_tab_has_session)
    monkeypatch.setattr(ttyd_mod, "_tmux_session_exists_async", fail_per_tab_has_session_async)
    monkeypatch.setattr(
        ttyd_mod, "_DEFAULT_TMUX_SESSION_EXISTS_ASYNC", fail_per_tab_has_session_async
    )

    manager = ttyd_mod.TTYDManager()

    async def noop_prune() -> None:
        return None

    monkeypatch.setattr(manager, "_prune_orphan_tmux_sessions", noop_prune)
    p_live = ttyd_mod.TTYDProcess(
        tab_id="11111111-1111-1111-1111-111111111111",
        name="live-tab",
        port=19001,
        cwd=str(tmp_path),
        agent_type=AgentType.TERMINAL,
        target=ExecutionTarget.LOCAL,
        session_kind=SessionKind.TERMINAL,
    )
    p_stopped = ttyd_mod.TTYDProcess(
        tab_id="22222222-2222-2222-2222-222222222222",
        name="stopped-tab",
        port=19002,
        cwd=str(tmp_path),
        agent_type=AgentType.TERMINAL,
        target=ExecutionTarget.LOCAL,
        session_kind=SessionKind.TERMINAL,
    )
    started_tabs: list[tuple[str, bool | None]] = []

    async def record_start(tab_id: str, session_exists: bool | None = None) -> None:
        started_tabs.append((tab_id, session_exists))

    monkeypatch.setattr(
        p_live,
        "start",
        lambda *, session_exists=None: record_start(p_live.tab_id, session_exists),
    )
    monkeypatch.setattr(
        p_stopped,
        "start",
        lambda *, session_exists=None: record_start(p_stopped.tab_id, session_exists),
    )
    manager.processes = {p_live.tab_id: p_live, p_stopped.tab_id: p_stopped}

    await manager.start_all_tabs()

    assert list_created_calls == 1
    assert started_tabs == [(p_live.tab_id, True)]
