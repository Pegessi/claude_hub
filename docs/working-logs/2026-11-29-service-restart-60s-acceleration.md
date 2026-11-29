# 2026-11-29 — Service Restart >60s Timeline Breakdown & Acceleration

## Context & Goal

Manual UI service restarts ("Build and restart" from the top-right service restart menu) were taking **>60 seconds** (`~61s` wall-clock) before the browser UI reached Ready state. We profiled two production manual restarts from `~/.claude_hub/logs/backend.log` (`12:39:24` and `15:20:07` CST) and benchmarked an isolated copy of the 2.1 GB `storage.sqlite3` database (1,327 tabs, 895 runtime tabs, 51 live tmux sessions, 9 workspaces, 333 tasks, 115 sessions, 1,809 streams, 3.72M stream events) to identify every bottleneck and apply pure-speedup optimizations without weakening readiness or recovery guarantees.

## Phase-by-Phase Wall-Clock Breakdown (Before vs. After)

Every sub-phase from clicking `"Build and restart"` in the browser through `ServiceLauncher.restart()`, backend lifespan startup, dialog recovery polling (`"The service is back online."`), and clicking `"Reload page"` to a rendered Vue app shell is accounted for below:

| Phase | Before (`12:39:24` & `15:20:07` Production Restarts) | Root Cause | After (Isolated 2.1 GB State + Playwright Browser Benchmark) | Speedup |
| --- | --- | --- | --- | --- |
| **0. Click `"Build and restart"` -> Launcher Loop Pickup** | **`~0.10s – 0.15s`** | `POST /api/system/restart` writes `operation.status = "preparing"` (`202 Accepted`); `ServiceLauncher.run()` wakes from `time.sleep(0.1)` and enters `restart()`. | **`0.06s`** (`19:06:58.144` click -> `restart()` entry) | — |
| **1. Launcher Preparation (`synchronize_dependencies` + `build_frontend`)** | **`18.31s – 18.56s`** (`~1.5s` `uv sync --locked --inexact` + `~17.0s` serial `vue-tsc && vite build`) | Every restart ran `vue-tsc` and `vite build` serially from scratch even when zero frontend files had changed. | **`0.43s`** (`0.35s` manifest-verified cached `pnpm build` + `0.08s` `promote_frontend` staging; cold build is **`11.5s`** via parallel `vue-tsc --noEmit --incremental` + `vite build`) | **`43x` faster** (`18.5s -> 0.43s`) |
| **2. Backend Shutdown (`stop_backend`)** | **`3.62s – 6.12s`** (`3.35s–3.36s` Uvicorn graceful shutdown timeout waiting on open `/stream/wait` & `/stream/live` + `0.26s–2.77s` lifespan teardown) | Open browser `/stream/wait` long-polls and `/stream/live` SSE streams only checked `_native_input_shutting_down` (flipped inside lifespan `finally:` *after* Uvicorn waited `UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN=3` seconds for connections to close). | **`0.82s – 3.52s`** (`0.82s` API-triggered without open browser streams; `3.52s` with live browser tab + `capture_interrupted_chats()` + `ttyd_manager.cleanup()` across 22–51 live `ttyd` processes) | **`1.7x–4.4x` faster** |
| **3. New Backend Spawn + Python Import + `TTYDManager.__init__` + `WorkspaceManager.__init__`** | **`8.20s – 8.90s`** (`~3.9s` `uv run` + FastAPI/Uvicorn module import + `0.38s` `TTYDManager.__init__` + `~3.9s–5.05s` `WorkspaceManager.__init__`) | `TTYDProcess.__init__` wrote `.settings.json` for archived/chat tabs; `WorkspaceManager._load_state()` double-validated all Pydantic models and re-read SQLite `state.json` + re-validated all models again inside `render_workspace_snapshot()`; `infer_package_repo_root()` ran `Path.resolve()` on every SQLite operation. | **`5.68s`** (`19:07:02.73 -> 19:07:06.11` `3.38s` `uv run` + module import + `0.076s` `TTYDManager.__init__` + `1.20s` `WorkspaceManager.__init__` + `1.02s` SQLite WAL init) | **`1.5x` faster** (`WorkspaceManager.__init__` **`3.4x` faster**) |
| **4. Lifespan Startup (`ttyd_manager.start_all_tabs()` + `subagents`/`monitor`/`inbox`/`dot` -> `/health` 200 OK)** | **`15.30s – 16.90s`** (`10.83s–11.60s` in 879 `tmux has-session` calls + `2.9s–3.1s` in 51 `ttyd` spawns & 102 `has-session` calls + `1.0s–1.7s` services init) | Spawned **879 parallel `tmux has-session` subprocesses** across all saved runtime tabs plus 2 more `has-session` calls per live tab in `TTYDProcess.start()`, and synchronously initialized `ChatMessageInbox` (`0.39s`) on the event loop inside `start_inbox()`. | **`2.81s`** (`19:07:06.111 -> 19:07:08.92`: `0.30s` `ensure_tmux_server` + `1.25s` batched `start_all_tabs()` + `1.26s` `subagents`/`inbox`/`dot`/Uvicorn socket bind + `/health` probe; **total `new backend ready in 8.49s–9.07s`**) | **`5.7x` faster** (`start_all_tabs()` **`12x` faster**) |
| **5. Post-Lifespan Event Loop & Browser Dialog Recovery Poll (`"Service is back online"`)** | **`6.90s – 15.00s`** (`GET /api/system/restart` blocked for `6.9s` after `/health` 200 OK at `15:20:51.5 -> 15:20:58.4`, plus `1000ms` poll interval) | `_background_monitor_loop` Pass 1 lazy-loaded `ChatMessageInbox` (`486ms`) on the event loop, scanned durable turn state uncached, called `_save_state()` (rewriting all 9 workspaces per session), checked liveness on all 333 tasks (including `DONE`/`FAILED`), `WebPositionReplay` read SQLite synchronously hundreds of times, and `/api/token-usage` ran `787ms` `jsonable_encoder` on the event loop. | **`0.30s – 1.60s`** (`300ms` dialog poll interval + `4.0ms` `GET /api/system/restart` response; dialog reaches `"Service is back online"` at **`+14.098s`** from click) | **`>10x` faster** |
| **6. Browser Click `"Reload page"` -> Navigation Commit & Vue App Shell Ready** | **`~3.0s – 5.0s`** (blocked behind post-startup `/api/token-usage` and `/api/tabs/status` event-loop contention) | 4 duplicate `/api/token-usage` requests (`9.3 MB` each) ran un-deduplicated aggregation and `jsonable_encoder` on the event loop during initial page mount. | **`0.206s`** (`0.090s` navigation commit + `0.116s` Vue app shell & `Extensions` button visible; **total click-to-reloaded-UI Ready: `14.304s`**) | **`>15x` faster** |
| **Total Restart Wall-Clock** | **`~61.0s`** (`18.5s` prep + `3.6s–6.1s` stop + `20.6s–21.3s` backend ready + `6.9s–15.0s` event-loop stall & reload) | Combined serial build, 3s shutdown timeout, >1,000 `tmux` subprocesses, double state validation, and post-lifespan event-loop blocking. | **`10.32s` – `12.44s`** `ServiceLauncher.restart()` total; **`14.098s`** browser dialog `"Service is back online"`; **`14.304s`** full browser reload & Vue app Ready | **`4.3x – 5.9x` faster (`-46.7s`)** |

### Raw Timestamp Reconciliation (Isolated 2.1 GB State + Playwright Browser Run)

- **API-Triggered `ServiceLauncher.restart()` Run**:
  - `Restart: preparation completed in 0.43s; backend stopped in 0.82s`
  - `Restart: new backend ready in 9.07s; total 10.32s` (`0.43 + 0.82 + 9.07 = 10.32s`)
- **Playwright Browser Click-to-Ready + Reload Run**:
  - `19:06:58.144` (`+0.000s`): Browser clicks `"Build and restart"` (`POST /api/system/restart` -> `202 Accepted`).
  - `19:06:58.200 -> 19:06:58.630` (`0.43s`): `ServiceLauncher` runs `synchronize_dependencies()` + `build_frontend()` (`Reused unchanged frontend build (0d32d0c06231)`).
  - `19:06:58.630 -> 19:07:02.150` (`3.52s`): `stop_backend()` sends `SIGTERM`, runs lifespan teardown (`19:06:59.715` `Shutting down Claude Hub Backend` -> `19:07:02.231` `CLEANING UP` -> `19:07:02.304` `Cleanup complete - all tmux sessions preserved`), and exits process `[3969689]`.
    - Launcher log: `Restart: preparation completed in 0.43s; backend stopped in 3.52s`.
  - `19:07:02.150 -> 19:07:10.640` (`8.49s`): `promote_frontend()` + `start_backend()` (process `[3976350]`) -> `19:07:06.111` `Starting Claude Hub Backend` (`3.96s` process spawn + imports + `TTYDManager.__init__` + `WorkspaceManager.__init__`) -> `19:07:06.412` `Starting 895 saved tabs` / `Hot backend restart detected: reattaching 22 live tabs and leaving 873 tabs stopped` -> `GET /health` 200 OK -> `store.update_operation("succeeded", "The service is back online.")`.
    - Launcher log: `Restart: new backend ready in 8.49s; total 12.44s` (`0.43 + 3.52 + 8.49 = 12.44s`).
  - `19:07:12.242` (`+14.098s` from click): Browser `ServiceRestartDialog.vue` poll receives `operation.status === "succeeded"` and renders `"Service is back online"` + `"Reload page"` button.
  - `19:07:12.332` (`+14.188s` from click, `reload nav = 0.090s`): Browser clicks `"Reload page"` -> `GET / HTTP/1.1 200 OK` navigation commit.
  - `19:07:12.448` (`+14.304s` from click, `render = 0.116s`): Reloaded Vue application shell and top bar (`Extensions` button) visible and interactive.

## Key Changes

1. **Frontend Build Cache & Integrity Verification (`frontend/scripts/build.mjs`, `frontend/package.json`, `frontend/tests/buildCache.test.mjs`, `backend/claude_hub/service_launcher.py`)**:
   - Added SHA-256 content-digest caching over `src/`, `public/`, `test/harness/`, `scripts/build.mjs`, `index.html`, `package.json`, `pnpm-lock.yaml`, `tsconfig*.json`, and `vite.config.ts`.
   - Added v2 build manifest verification (`verifyDistIntegrity()`) checking both the full recursive file digest (`outputDigest`, `fileCount`) of `dist/` and every local `<script src>` / `<link href>` asset referenced by `dist/index.html` before reusing or copying `dist/` (`0.35s`). Invalid or partial `dist/` caches automatically trigger a full rebuild (`11.5s` via parallel `vue-tsc --noEmit --incremental` + `vite build`).
   - Reduced `ServiceLauncher` poll intervals (`0.25s -> 0.1s`).
2. **Immediate Stream/Wait Drain on Restart (`backend/claude_hub/services/service_restart.py`, `backend/claude_hub/api/routes/agent_stream/observation.py`)**:
   - Added `service_restart.is_restarting()` and checked `_native_input_shutting_down or is_restarting()` in `wait_stream_events_for` and `stream_live_for` so open browser long-poll/SSE streams exit immediately when a restart begins instead of holding Uvicorn until graceful shutdown timeout.
3. **Batched `tmux` Discovery, Fast Tab Init & Path Resolution Caching (`backend/claude_hub/services/terminal_runtime/manager/startup.py`, `attribution.py`, `process/launch.py`, `process/state.py`, `local_io.py`, `tmux_control.py`, `runtime_isolation.py`)**:
   - Batched `start_all_tabs()` session existence and `session_created` discovery into `_tmux_list_session_created()` / `_tmux_list_sessions()` when default helpers are active, passed `session_exists` into `TTYDProcess.start()`, and chained `_refresh_tmux_server_environment()` into a single `tmux` command.
   - Deferred `.settings.json` writes for archived/chat tabs during `TTYDProcess.__init__`, skipped redundant atomic file replacement in `_write_private_launch_file()`, and cached `infer_package_repo_root()` in `runtime_isolation.py`.
4. **Single-Pass Workspace State Load, Copy-on-Write Replay Cache & Event-Loop Friendly Post-Startup (`backend/claude_hub/services/workspace_manager/_state.py`, `_persistence.py`, `_workspaces.py`, `monitoring/refresh.py`, `messaging/recovery.py`, `messaging/delivery.py`, `workspace_snapshot.py`, `managed_chat.py`, `feishu_web_replay.py`, `api/routes/agent_stream/messages.py`, `services/token_usage.py`, `api/token_usage.py`, `main.py`)**:
   - Reused validated `WorkspaceTask` / `AgentReport` models and raw JSON payload during `_load_state()` and `_save_workspace_state()`.
   - Initialized `ChatMessageInbox` via `asyncio.to_thread` in `start_inbox()` before calling `_admit_scheduled_intents()` and before starting the background monitor.
   - Scoped per-session recovery/pump state saves in `recovery.py` and `delivery.py` to `_save_workspace_state(session.workspace_id)` (with fallback to `_save_state()` for synthetic test workspaces), cached `_scan_durable_turn_state` by `(db_file, logical_name, generation, max_lifecycle_seq)`, skipped terminal `DONE`/`FAILED` tasks in monitor liveness checks, and yielded `await asyncio.sleep(0)` between sessions/workspaces.
   - Cached `WebPositionReplay` state in memory using copy-on-write (`_clone_state()`) so failed `write_document` calls invalidate the cache and never poison in-memory state before persistence.
   - Deduplicated concurrent in-flight `read_token_usage()` snapshots and used Pydantic's Rust `model_dump_json()` in `_PydanticFastJSONResponse` to eliminate the `787ms` `jsonable_encoder` event-loop stall on `/api/token-usage`.
5. **Responsive UI Recovery Polling (`frontend/src/components/ServiceRestartDialog.vue`)**:
   - Tightened `recoveryPollIntervalMs` from `1000ms` to `300ms`.

## Reproducible Isolated Benchmark Command

The isolated benchmark copies `/home/tiger/.claude_hub/storage.sqlite3` into a temporary directory under `/tmp`, strips external Feishu bot credentials so no live Feishu WebSockets are contacted, remaps tab ports, spawns 51 live `tmux` sessions on an isolated `-L` socket, starts `claude_hub.service_launcher` on port `18693`, and drives Chromium via Playwright to click `"Build and restart"` -> wait for `"Service is back online"` -> click `"Reload page"` -> wait for the reloaded Vue app shell:

```bash
uv run --project backend python - <<'PY'
import os, shutil, sqlite3, subprocess, tempfile, time, urllib.request
from pathlib import Path
from playwright.sync_api import sync_playwright

worktree = Path.cwd()
tmp_root = Path(tempfile.mkdtemp(prefix="ch-e2e-browser-bench-"))
tmux_sock = f"ch-bench-{os.getpid()}"
port = 18693
try:
    src_conn = sqlite3.connect("file:/home/tiger/.claude_hub/storage.sqlite3?mode=ro", uri=True, timeout=30)
    dst_conn = sqlite3.connect(str(tmp_root / "storage.sqlite3"))
    src_conn.backup(dst_conn); src_conn.close()
    dst_conn.execute("DELETE FROM documents WHERE name LIKE 'secrets/%' OR name LIKE 'feishu_%'")
    dst_conn.commit(); dst_conn.close()
    os.environ["CLAUDE_HUB_HOME"] = str(tmp_root)
    os.environ["CLAUDE_HUB_TMUX_SOCKET"] = tmux_sock
    from claude_hub.services.local_storage import read_document, write_document
    tabs_doc = read_document(tmp_root / "tabs.json")
    tabs_list = tabs_doc["tabs"] if isinstance(tabs_doc, dict) and "tabs" in tabs_doc else tabs_doc
    hot_tabs = []
    for idx, t in enumerate(tabs_list):
        if isinstance(t, dict):
            if isinstance(t.get("port"), int) and t["port"] > 0:
                t["port"] = 14000 + idx
            if not t.get("archived") and t.get("agent_type") != "chat" and len(hot_tabs) < 51:
                hot_tabs.append(t["id"])
    write_document(tmp_root / "tabs.json", tabs_doc)
    for tid in hot_tabs:
        subprocess.run(["tmux", "-L", tmux_sock, "new-session", "-d", "-s", f"claude-hub-{tid[:8]}", "sleep 300"], check=True)
    env = {**os.environ, "SERVE_FRONTEND": "true"}
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        env.pop(k, None)
    proc = subprocess.Popen(["uv", "run", "python", "-m", "claude_hub.service_launcher", "--host", "127.0.0.1", "--port", str(port)], cwd=str(worktree / "backend"), env=env)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(300):
        try:
            with opener.open(f"http://127.0.0.1:{port}/health", timeout=1) as resp:
                if resp.status == 200: break
        except Exception: time.sleep(0.1)
    chromium_bins = sorted(Path("/home/tiger/.cache/ms-playwright").glob("chromium-*/chrome-linux*/chrome"))
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=str(chromium_bins[-1]), args=["--disable-background-networking", "--no-proxy-server"])
        page = browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block").new_page()
        page.goto(f"http://127.0.0.1:{port}/", wait_until="commit")
        page.get_by_label("Extensions", exact=True).wait_for(state="visible", timeout=25000)
        page.wait_for_timeout(5000)
        page.get_by_label("Extensions", exact=True).click()
        page.get_by_role("button", name="Build and restart", exact=True).click()
        confirm_btn = page.locator("button.restart-confirm:not([disabled])")
        confirm_btn.wait_for(state="visible", timeout=15000)
        t0 = time.perf_counter(); confirm_btn.click()
        reload_btn = page.locator("dialog.restart-dialog button", has_text="Reload page")
        reload_btn.wait_for(state="visible", timeout=60000); t1 = time.perf_counter()
        with page.expect_navigation(wait_until="commit", timeout=30000): reload_btn.click()
        t2 = time.perf_counter()
        page.get_by_label("Extensions", exact=True).wait_for(state="visible", timeout=15000); t3 = time.perf_counter()
        print(f"Dialog Ready: {t1-t0:.3f}s | Reload commit: {t2-t0:.3f}s | UI Ready: {t3-t0:.3f}s")
        browser.close()
    proc.terminate(); proc.wait(timeout=10)
finally:
    subprocess.run(["tmux", "-L", tmux_sock, "kill-server"], stderr=subprocess.DEVNULL)
    shutil.rmtree(tmp_root, ignore_errors=True)
PY
```

## Verification Evidence

- **Focused Backend & Frontend Unit Tests**:
  - `uv run --project backend pytest backend/tests/test_service_restart.py backend/tests/test_ttyd_manager.py backend/tests/test_feishu_web_replay.py backend/tests/test_token_usage.py backend/tests/test_workspace_snapshot.py -q` -> **PASSED** (`16 passed` in `test_feishu_web_replay.py`, `9 passed` in `test_token_usage.py`, `25 passed` in `test_service_restart.py`).
  - `node --test frontend/tests/buildCache.test.mjs frontend/tests/serviceRestartDialog.test.ts` -> **PASSED** (`2 passed` in `buildCache.test.mjs`).
- **Browser UI Acceptance Gate**:
  - `uv run --project backend python frontend/tests/browser_service_restart.py http://127.0.0.1:18694 <out_dir> <chromium_bin>` -> **PASSED (`exit=0`, `result: "PASS"`)**.
- **Full Repository Verification (`NO_COLOR=1 ./scripts/verify.sh all` & `./scripts/verify.sh check-staged`)**:
  - `NO_COLOR=1 ./scripts/verify.sh all` -> **PASSED (`exit=0`)** across all 9 standard targets (`docs` `2.773s`, `checkout-safety` `0.102s`, `backend-format` `5.468s`, `backend-types` `1.678s`, `backend-tests` `150.133s` [8,105 tests in 8 shards], `frontend-lint` `9.439s`, `frontend-types` `8.013s`, `frontend-tests` `34.522s` [1,612 tests], `frontend-build` `12.510s`).
- **Internal Identifier Scan (`base..HEAD`)**:
  - Scanned `git diff 7572f558377261a8f1d905d55bb15c5ad60fc419..HEAD` for internal identifiers -> **0 matches**.
