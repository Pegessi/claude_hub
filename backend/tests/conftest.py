import os
import re
import shutil
import socket
import tempfile
import uuid
from difflib import unified_diff
from pathlib import Path
from typing import AsyncGenerator, Generator
from urllib.parse import urlparse

import pytest
import requests
from httpx import ASGITransport, AsyncClient
from playwright.sync_api import Page

pytest_plugins = ["tests.ci_health"]

_EXTERNAL_TEST_BACKEND = os.environ.get("CLAUDE_HUB_TEST_BACKEND_URL")
_OWNED_TEST_RUNTIME: Path | None = None
if _EXTERNAL_TEST_BACKEND:
    BACKEND_URL = _EXTERNAL_TEST_BACKEND.rstrip("/")
else:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _port_probe:
        _port_probe.bind(("127.0.0.1", 0))
        _test_backend_port = _port_probe.getsockname()[1]
    BACKEND_URL = f"http://127.0.0.1:{_test_backend_port}"
    _OWNED_TEST_RUNTIME = Path(tempfile.mkdtemp(prefix="claude-hub-pytest-"))
    os.environ["CLAUDE_HUB_HOME"] = str(_OWNED_TEST_RUNTIME)
    os.environ["CLAUDE_HUB_TMUX_SOCKET"] = f"ch-pytest-{uuid.uuid4().hex[:12]}"

# Unit and integration tests must never probe a developer's configured provider
# endpoint. Tests for route selection pass an explicit environment and probe.
os.environ["CLAUDE_HUB_PROVIDER_NETWORK_MODE"] = "inherit"
# Lifespan and child-backend tests must never run resident external patrols.
os.environ["CLAUDE_HUB_DISABLE_PATROL_LOOP"] = "1"

# Import only after owned-test isolation is installed. Importing this module
# initializes the services package, whose managers bind runtime paths eagerly.
from claude_hub.services.runtime_isolation import tmux_command  # noqa: E402

# Every Task status change must follow the transition table in tests.
os.environ.setdefault("CLAUDE_HUB_STRICT_TASK_TRANSITIONS", "1")

# Keep CLI base-URL resolution hermetic: otherwise every in-process CLI
# invocation without an explicit --base-url would health-probe real
# 127.0.0.1/[::1] loopback addresses (up to a second each when black-holed).
# Tests for the probe behavior clear/override this themselves.
os.environ.setdefault("CLAUDE_HUB_HOST", "127.0.0.1")

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _test_tmux_command(*args: str) -> list[str]:
    """Use an explicit test socket when supplied, else preserve legacy default."""
    if os.environ.get("CLAUDE_HUB_TMUX_SOCKET"):
        return tmux_command(*args)
    return ["tmux", *args]


def _e2e_timeout_scale() -> float:
    """Multiplier applied to Playwright wait deadlines in the replay E2E tests.

    The browser-driven terminal tests assert that history renders within fixed
    deadlines (mostly 12s). Those budgets are comfortable on a developer laptop
    but too tight on shared CI runners, where CPU contention slows xterm.js
    rendering and tmux/ttyd startup enough to blow past them deterministically.
    Set ``CLAUDE_HUB_E2E_TIMEOUT_SCALE`` (e.g. 3) in CI to widen every deadline
    without changing local behaviour (default 1.0). Values below 1.0 are
    clamped to 1.0 so the env var can only ever relax, never tighten, deadlines.
    """
    raw = os.environ.get("CLAUDE_HUB_E2E_TIMEOUT_SCALE", "1")
    try:
        scale = float(raw)
    except ValueError:
        return 1.0
    return scale if scale > 1.0 else 1.0


E2E_TIMEOUT_SCALE = _e2e_timeout_scale()


def scale_timeout(timeout: float) -> float:
    """Scale a raw timeout/poll budget by ``E2E_TIMEOUT_SCALE``."""
    return timeout * E2E_TIMEOUT_SCALE


# ── helpers ──────────────────────────────────────────────────────────────


def normalize_terminal_output(text: str) -> list[str]:
    """Normalize terminal output for comparison.

    Strip CR, trim trailing whitespace per line, remove trailing blank lines.
    """
    lines = ANSI_ESCAPE_RE.sub("", text).replace("\r", "").split("\n")
    lines = [l.rstrip() for l in lines]
    while lines and lines[-1] == "":
        lines.pop()
    return lines


def diff_summary(actual: list[str], expected: list[str]) -> str:
    """Produce readable diff for assertion failure."""
    diff = unified_diff(expected, actual, lineterm="", fromfile="tmux", tofile="xterm")
    return "\n".join(diff)


def capture_pane_sync(session_name: str, start: str = "-100000", end: str = "") -> str:
    """Run tmux capture-pane synchronously and return stdout."""
    import subprocess

    args = _test_tmux_command("capture-pane", "-p", "-e", "-S", start, "-t", session_name)
    if end:
        args.extend(["-E", end])
    result = subprocess.run(args, capture_output=True, text=True)
    return result.stdout


def tmux_pane_width(session_name: str) -> int:
    """Return the tmux pane width, or 0 when the session is unavailable."""
    import subprocess

    result = subprocess.run(
        _test_tmux_command("display-message", "-p", "-t", session_name, "#{pane_width}"),
        capture_output=True,
        text=True,
    )
    try:
        return int(result.stdout.strip())
    except ValueError:
        return 0


def send_keys_sync(session_name: str, *keys: str) -> None:
    """Send keys to a tmux session synchronously."""
    import subprocess

    subprocess.run(
        _test_tmux_command("send-keys", "-t", session_name, *keys),
        capture_output=True,
    )


def tmux_session_exists(session_name: str) -> bool:
    """Check if a tmux session exists."""
    import subprocess

    result = subprocess.run(
        _test_tmux_command("has-session", "-t", session_name),
        capture_output=True,
    )
    return result.returncode == 0


def local_requests_session() -> requests.Session:
    """Create a session for loopback requests that ignores proxy env vars."""
    session = requests.Session()
    session.trust_env = False
    return session


def backend_health_ok(session: requests.Session) -> bool:
    try:
        resp = session.get(f"{BACKEND_URL}/health", timeout=1)
    except requests.RequestException:
        return False
    return resp.status_code == 200


def read_tail(path: Path, max_chars: int = 4000) -> str:
    try:
        return path.read_text(errors="ignore")[-max_chars:].strip()
    except OSError:
        return ""


def backend_bind() -> tuple[str, int]:
    """Return host/port for the real test backend server."""
    parsed = urlparse(BACKEND_URL)
    return parsed.hostname or "127.0.0.1", parsed.port or 8173


# Playwright sync E2E leaves a running asyncio loop, which breaks
# pytest-asyncio's Runner.run() for every subsequent async test in the session.
_PLAYWRIGHT_DEFER_MODULES = frozenset(
    {
        "tests.test_terminal_input_latency_perf",
        "tests.test_terminal_replay",
        "tests.test_terminal_hmr_recovery_e2e",
        "tests.test_goal_ui_browser",
    }
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Run Playwright terminal replay E2E last so it cannot poison async tests."""
    deferred: list[pytest.Item] = []
    ordered: list[pytest.Item] = []
    for item in items:
        module_name = getattr(getattr(item, "module", None), "__name__", "")
        if module_name in _PLAYWRIGHT_DEFER_MODULES:
            deferred.append(item)
        else:
            ordered.append(item)
    items[:] = ordered + deferred


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Clean an owned test runtime even when no backend fixture was requested."""
    if _OWNED_TEST_RUNTIME is None:
        return
    import subprocess

    subprocess.run(tmux_command("kill-server"), capture_output=True)
    shutil.rmtree(_OWNED_TEST_RUNTIME, ignore_errors=True)


# ── fixtures ─────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def backend_server() -> Generator[None, None, None]:
    """Start an isolated backend, unless an external URL was explicitly supplied."""
    import subprocess
    import time

    session = local_requests_session()
    if _EXTERNAL_TEST_BACKEND:
        if not backend_health_ok(session):
            raise RuntimeError(
                f"Explicit test backend is not healthy: {BACKEND_URL}. "
                "Start it first or unset CLAUDE_HUB_TEST_BACKEND_URL to use "
                "the isolated pytest-managed backend."
            )
        yield
        return

    backend_dir = Path(__file__).parent.parent
    venv_python = backend_dir / ".venv" / "bin" / "python"

    # Fallback: use sys.executable if venv not found
    if not venv_python.exists():
        import sys

        venv_python = Path(sys.executable)

    log_path = backend_dir / ".pytest-backend.log"
    log_file = log_path.open("wb")
    backend_host, backend_port = backend_bind()

    proc = subprocess.Popen(
        [
            str(venv_python),
            "-m",
            "uvicorn",
            "claude_hub.main:app",
            "--host",
            backend_host,
            "--port",
            str(backend_port),
            "--log-level",
            "error",
        ],
        cwd=str(backend_dir),
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )

    # Wait for server to be ready
    for _ in range(50):
        if backend_health_ok(session):
            break
        time.sleep(0.2)
    else:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        finally:
            log_file.close()
        log_tail = read_tail(log_path)
        raise RuntimeError(
            f"Backend server failed to start on {BACKEND_URL}."
            f"{chr(10) + log_tail if log_tail else ''}"
        )

    try:
        yield
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()
        if _OWNED_TEST_RUNTIME is not None:
            subprocess.run(tmux_command("kill-server"), capture_output=True)
            shutil.rmtree(_OWNED_TEST_RUNTIME, ignore_errors=True)


@pytest.fixture(autouse=True)
def _cursor_recovery_cli_capability(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Give the mocked ACP recovery transport its supported Plan-mode CLI.

    This regression exercises recovery, not host CLI discovery. Its fake ACP
    process supports Plan mode; a runner without ``agent`` must model that same
    capability. Keep the double local to this case so capability rejection tests
    and all other discovery paths retain their own contracts. The owning test
    module exceeds the source-size budget, so the fixture lives here.
    """
    if request.node.nodeid != (
        "tests/test_agent_stream_native.py::"
        "test_cursor_acp_tailer_survives_recovery_restart_and_isolates_subagent_threads"
    ):
        return

    from claude_hub.services.agent_stream import native

    def supported_plan_mode(binary: str, flag: str) -> bool:
        assert (binary, flag) == ("agent", "--mode")
        return True

    monkeypatch.setattr(native, "_help_confirms_plan_mode", supported_plan_mode)


@pytest.fixture(autouse=True)
def _shorten_agent_prompt_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop tests from idling through the production agent-prompt budget.

    Bootstrap waits up to ``AGENT_PROMPT_WAIT_SECONDS`` for a real agent TUI to
    print a usable prompt. Fake terminals never print one, so the wait always
    ran to its full 25s: one agent creation cost 25s, a test creating two cost
    50s, and those tests alone dominated the suite's wall time.

    The wait loop, its readiness predicate and its fail-closed handling of the
    Codex update dialog are untouched — only the budget shrinks, so a stub that
    does report readiness still short-circuits exactly as before. Tests that
    assert on the handshake itself override this again locally.
    """
    messaging = __import__(
        "claude_hub.services.workspace_manager._messaging",
        fromlist=["AGENT_PROMPT_WAIT_SECONDS"],
    )
    monkeypatch.setattr(messaging, "AGENT_PROMPT_WAIT_SECONDS", 0.5, raising=True)


@pytest.fixture(scope="session", autouse=True)
def _scale_playwright_timeouts() -> Generator[None, None, None]:
    """Widen Playwright wait deadlines by ``E2E_TIMEOUT_SCALE`` on slow runners.

    When ``CLAUDE_HUB_E2E_TIMEOUT_SCALE`` is left at its default (1.0) this is a
    no-op, so local runs behave exactly as before. In CI we set it to a larger
    value to multiply every ``page.wait_for_*`` deadline at once instead of
    editing ~40 individual ``timeout=`` literals. Only true deadlines
    (``wait_for_function`` / ``wait_for_selector``) are scaled; deliberate fixed
    pauses (``wait_for_timeout`` observation windows) are left untouched.
    Patching the Page class (not an instance) means it never forces a browser
    launch for the pure backend functional tests — the wrappers only run when an
    E2E test actually calls these methods.
    """
    if E2E_TIMEOUT_SCALE == 1.0:
        yield
        return

    from playwright.sync_api import Page as _Page

    originals = {name: getattr(_Page, name) for name in ("wait_for_function", "wait_for_selector")}

    def make_kwarg_wrapper(orig):  # type: ignore[no-untyped-def]
        def wrapper(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            if kwargs.get("timeout") is not None:
                kwargs["timeout"] = kwargs["timeout"] * E2E_TIMEOUT_SCALE
            return orig(self, *args, **kwargs)

        return wrapper

    _Page.wait_for_function = make_kwarg_wrapper(originals["wait_for_function"])  # type: ignore[method-assign]
    _Page.wait_for_selector = make_kwarg_wrapper(originals["wait_for_selector"])  # type: ignore[method-assign]

    try:
        yield
    finally:
        for name, orig in originals.items():
            setattr(_Page, name, orig)


@pytest.fixture
async def client() -> AsyncGenerator[AsyncClient, None]:
    """Provide an httpx AsyncClient pointing at the FastAPI app."""
    from claude_hub.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def terminal_tab(backend_server: None) -> Generator[dict, None, None]:
    """Create a terminal tab for testing, with guaranteed cleanup.

    Also ensures the tmux session exists by making an initial connection
    via Playwright (ttyd creates the tmux session lazily on first WS connect).
    """
    session = local_requests_session()

    # Create tab via API
    resp = session.post(
        f"{BACKEND_URL}/api/tabs",
        json={"name": "test-replay", "agent_type": "terminal"},
    )
    assert resp.status_code == 201, f"Failed to create tab: {resp.text}"
    tab = resp.json()

    yield tab

    # Cleanup: delete tab (kills tmux session too)
    try:
        session.delete(f"{BACKEND_URL}/api/tabs/{tab['id']}", timeout=5)
    except requests.RequestException:
        pass


@pytest.fixture(autouse=True)
def _isolate_provider_quota_snapshots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every test its own persisted quota snapshots.

    Provider quota is served stale-while-revalidate from a snapshot on disk, so
    a test that probed a provider would otherwise hand its reading to the next
    test, which then sees a cache hit where it expects a cold probe. Tests that
    verify the persistence itself point this at their own directory.
    """
    monkeypatch.setenv("CLAUDE_HUB_QUOTA_SNAPSHOT_DIR", str(tmp_path / "provider-quota-snapshots"))


@pytest.fixture(autouse=True)
def _isolate_maso_archive_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """New lifecycle side effects must never contact a developer's MASO service."""
    import httpx

    from claude_hub.services import maso_session_archive

    def client(**kwargs):
        return httpx.AsyncClient(
            **kwargs, transport=httpx.MockTransport(lambda _request: httpx.Response(200))
        )

    monkeypatch.setattr(maso_session_archive, "AsyncClient", client)


@pytest.fixture(autouse=True)
def _cleanup_pooled_feishu_http_clients() -> Generator[None, None, None]:
    """Close any module-pooled FeishuWebClient HTTP clients created during a test."""
    yield
    from claude_hub.services.feishu_web_session.client import (
        reset_pooled_feishu_http_clients_sync,
    )

    reset_pooled_feishu_http_clients_sync()
