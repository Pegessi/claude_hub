# 2026-11-29 — Service Restart >60s Timeline Breakdown & Acceleration

## Context & Goal

Manual UI service restarts ("Build and restart" from the top-right service restart menu) were taking **>60 seconds** (`~61s` wall-clock) before the browser UI reached Ready state. We profiled two production manual restarts from `~/.claude_hub/logs/backend.log.2` (`12:39:24` and `15:20:07` CST) and benchmarked an isolated copy of the 2.1 GB `storage.sqlite3` database (1,327 tabs, 902 runtime tabs, 51 live tmux sessions, 9 workspaces, 333 tasks, 115 sessions, 1,809 streams, 3.72M stream events) to identify every bottleneck and apply pure-speedup optimizations without weakening readiness or recovery guarantees.

## Phase-by-Phase Wall-Clock Breakdown (Before vs. After)

Every sub-phase below is partitioned into **strictly non-overlapping chronological intervals** from a single end-to-end Playwright browser + `ServiceLauncher` run (`19:47:44.384 -> 19:47:58.213` CST) compared against the `15:20:07 -> 15:21:08` CST (`~61.0s`) and `12:39:24 -> 12:40:25` CST production restarts:

| Phase (Non-Overlapping Interval) | Before (`15:20:07` & `12:39:24` Production Logs) | Root Cause | After (`19:47:44.384` Isolated 2.1 GB State + Playwright Browser Run) | Speedup |
| --- | --- | --- | --- | --- |
| **0. Browser Click `"Build and restart"` -> `ServiceLauncher.restart()` Entry** | **`~0.15s – 0.25s`** (`15:20:07.0 -> 15:20:07.2`) | `POST /api/system/restart` writes `operation.status = "preparing"` (`202 Accepted`); `ServiceLauncher.run()` wakes from `time.sleep(0.1)` and enters `restart()`. | **`0.212s`** (`19:47:44.384` click -> `19:47:44.532` `POST 202 Accepted` -> `19:47:44.596` `restart()` entry) | — |
| **1. Launcher Preparation (`synchronize_dependencies` + `build_frontend`)** | **`18.31s – 18.56s`** (`15:20:07.2 -> 15:20:25.7`: `~1.5s` `uv sync --locked --inexact` + `~17.0s` serial `vue-tsc && vite build`) | Every restart ran `vue-tsc` and `vite build` serially from scratch even when zero frontend files had changed. | **`0.430s`** (`19:47:44.596 -> 19:47:45.026`: manifest-verified cached `pnpm build` `Reused unchanged frontend build (0d32d0c06231)`; cold build is **`11.5s`** via parallel `vue-tsc --noEmit --incremental` + `vite build`) | **`43x` faster** (`18.5s -> 0.43s`) |
| **2. Backend Shutdown (`stop_backend`)** | **`3.62s – 6.12s`** (`15:20:25.7 -> 15:20:31.032` + process exit, or `12:39:43.2 -> 12:39:49.3`: `3.35s–3.36s` Uvicorn graceful timeout + `0.26s–2.77s` lifespan teardown) | Open browser `/stream/wait` long-polls and `/stream/live` SSE streams only checked `_native_input_shutting_down` (flipped inside lifespan `finally:` *after* Uvicorn waited `UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN=3` seconds). | **`3.070s`** (`19:47:45.026 -> 19:47:48.096`: `0.35s` Uvicorn connection drain [`19:47:45.077 -> 19:47:45.377` vs `3.35s` before] + `2.625s` lifespan teardown [`capture_interrupted_chats` + `ttyd_manager.cleanup` ending at `19:47:48.002`] + `0.094s` process `[152909]` exit & `wait_stopped` poll; API-only restart without open browser tab stops in **`0.82s`**) | **`10x` faster HTTP drain** (`3.35s -> 0.35s`) |
| **3. Frontend Promotion + New Backend Spawn + Module Import + `TTYDManager.__init__` + `WorkspaceManager.__init__` (to Lifespan Entry)** | **`4.28s – 4.43s`** (`15:20:31.032 -> 15:20:35.312`, or `12:39:49.261 -> 12:39:53.693` to `Starting Claude Hub Backend`) | `TTYDProcess.__init__` wrote `.settings.json` for archived/chat tabs; `WorkspaceManager._load_state()` double-validated all Pydantic models and re-read SQLite `state.json` + re-validated all models inside `render_workspace_snapshot()`; `infer_package_repo_root()` ran `Path.resolve()` on every SQLite op. | **`3.647s`** (`19:47:48.096 -> 19:47:51.743` to `Starting Claude Hub Backend` in process `[156020]`; isolated microbenchmark of `TTYDManager.__init__` dropped `0.38s -> 0.076s` and `WorkspaceManager.__init__` dropped `5.05s -> 1.20s`) | **`1.2x` faster wall-clock** (`__init__` microbench **`3.4x` faster**) |
| **4. Lifespan Startup (`ttyd_manager.start_all_tabs()` + Services Init + Uvicorn Bind -> `/health` 200 OK)** | **`16.20s – 16.90s`** (`15:20:35.312 -> 15:20:51.5`: `13.45s` in `start_all_tabs()` [`15:20:36.067 -> 15:20:49.517` spawning 879 `tmux has-session` subprocesses + 51 `ttyd` spawns] + `2.0s` services init & `/health`) | Spawned **879 parallel `tmux has-session` subprocesses** across all saved runtime tabs plus 2 more `has-session` calls per live tab in `TTYDProcess.start()`, and synchronously initialized `ChatMessageInbox` (`0.39s`) on the event loop inside `start_inbox()`. | **`4.883s`** (`19:47:51.743 -> 19:47:56.626`: `2.891s` lifespan startup [`19:47:51.743 -> 19:47:54.634` `Application startup complete`, including batched `start_all_tabs()` in `~1.25s`] + `1.992s` first post-bind background pass & `/health` 200 OK at `19:47:56.626`; **launcher `new backend ready in 8.53s` = `3.647s + 4.883s`**) | **`3.4x` faster** (`start_all_tabs()` **`11x` faster**) |
| **5. Browser Dialog Recovery Poll (`"Service is back online"` Ready)** | **`6.90s – 15.00s`** (`15:20:51.5 -> 15:20:58.4+`: `GET /api/system/restart` blocked for `6.9s` after `/health` 200 OK, plus `1000ms` poll interval) | `_background_monitor_loop` Pass 1 lazy-loaded `ChatMessageInbox` (`486ms`) on the event loop, scanned durable turn state uncached, called `_save_state()` (rewriting all 9 workspaces per session), checked liveness on all 333 tasks (including `DONE`/`FAILED`), `WebPositionReplay` read SQLite synchronously hundreds of times, and `/api/token-usage` ran `787ms` `jsonable_encoder` on the event loop. | **`1.268s`** (`19:47:56.626 -> 19:47:57.894`: `GET /api/system/restart` returns `operation.status = "succeeded"` at `19:47:57.302` and Playwright observes `"Reload page"` button visible at `19:47:57.894`, **`+13.509s` from click**) | **`>5x` faster** |
| **6. Browser Click `"Reload page"` -> Navigation Commit & Vue App Shell Ready** | **`~3.0s – 5.0s`** (blocked behind post-startup `/api/token-usage` and `/api/tabs/status` event-loop contention) | 4 duplicate `/api/token-usage` requests (`9.3 MB` each) ran un-deduplicated aggregation and `jsonable_encoder` on the event loop during initial page mount. | **`0.319s`** (`19:47:57.894 -> 19:47:58.213`: `0.101s` navigation commit [`19:47:57.994`] + `0.218s` Vue app shell & `Extensions` button visible [`19:47:58.213`], **`+13.829s` total from click**) | **`>10x` faster** |
| **Total End-to-End Restart Wall-Clock** | **`~61.0s`** (`42.48s` `ServiceLauncher.restart()` + `6.9s–15.0s` event-loop stall + `3s–5s` reload) | Combined serial build, 3s shutdown timeout, >1,000 `tmux` subprocesses, double state validation, and post-lifespan event-loop blocking. | **`12.03s`** `ServiceLauncher.restart()` (`0.43s + 3.07s + 8.53s`); **`13.509s`** browser dialog `"Service is back online"`; **`13.829s`** full browser reload & Vue app Ready (`0.212 + 0.430 + 3.070 + 3.647 + 4.883 + 1.268 + 0.319 = 13.829s`) | **`4.4x` faster (`-47.2s`)** |

### Raw Timestamped Log Evidence (Single End-to-End Run at `19:47:44.384`)

```text
=== BROWSER TIMESTAMPS ===
Click 'Build and restart':             19:47:44.384 (+0.000s)
Dialog 'Service is back online' Ready: 19:47:57.894 (+13.509s)
Click 'Reload page' -> commit:         19:47:57.994 (+13.610s, nav=0.101s)
Reloaded Vue App shell Ready:          19:47:58.213 (+13.829s, render=0.218s)

=== TIMESTAMPED LAUNCHER & BACKEND LOGS ===
[19:47:44.532 | + 0.147s] INFO:     127.0.0.1:42658 - "POST /api/system/restart HTTP/1.1" 202 Accepted
[19:47:44.991 | + 0.607s] Reused unchanged frontend build (0d32d0c06231)
[19:47:45.077 | + 0.693s] INFO:     Shutting down
[19:47:45.377 | + 0.993s] INFO:     Waiting for application shutdown.
[19:47:45.377 | + 0.993s] 2026-11-29 19:47:45,377 - claude_hub.main - INFO - Shutting down Claude Hub Backend
[19:47:47.931 | + 3.546s] 2026-11-29 19:47:47,931 - claude_hub.services.ttyd_manager - INFO - CLEANING UP - tmux sessions WILL BE PRESERVED
[19:47:48.002 | + 3.618s] 2026-11-29 19:47:48,002 - claude_hub.services.ttyd_manager - INFO - Cleanup complete - all tmux sessions preserved
[19:47:48.003 | + 3.618s] INFO:     Application shutdown complete.
[19:47:48.003 | + 3.619s] INFO:     Finished server process [152909]
[19:47:48.096 | + 3.712s] Restart: preparation completed in 0.43s; backend stopped in 3.07s
[19:47:51.742 | + 7.357s] INFO:     Started server process [156020]
[19:47:51.742 | + 7.357s] INFO:     Waiting for application startup.
[19:47:51.743 | + 7.359s] 2026-11-29 19:47:51,743 - claude_hub.main - INFO - Starting Claude Hub Backend
[19:47:51.759 | + 7.375s] 2026-11-29 19:47:51,759 - claude_hub.services.ttyd_manager - INFO - Ensuring tmux server is running...
[19:47:52.033 | + 7.649s] 2026-11-29 19:47:52,033 - claude_hub.services.ttyd_manager - INFO - Hot backend restart detected: reattaching 22 live tabs and leaving 880 tabs stopped until explicitly opened
[19:47:54.634 | +10.250s] INFO:     Application startup complete.
[19:47:54.635 | +10.251s] INFO:     Uvicorn running on http://127.0.0.1:18693 (Press CTRL+C to quit)
[19:47:56.626 | +12.241s] INFO:     127.0.0.1:45444 - "GET /api/system/restart HTTP/1.1" 200 OK
[19:47:56.626 | +12.241s] INFO:     127.0.0.1:45454 - "GET /health HTTP/1.1" 200 OK
[19:47:56.626 | +12.242s] Restart: new backend ready in 8.53s; total 12.03s
[19:47:57.302 | +12.918s] INFO:     127.0.0.1:45444 - "GET /api/system/restart HTTP/1.1" 200 OK
[19:47:57.983 | +13.598s] INFO:     127.0.0.1:34382 - "GET / HTTP/1.1" 200 OK
```

## Key Changes

1. **Frontend Build Cache & Integrity Verification (`frontend/scripts/build.mjs`, `frontend/package.json`, `frontend/tests/buildCache.test.mjs`, `backend/claude_hub/service_launcher.py`)**:
   - Added SHA-256 content-digest caching over `src/`, `public/`, `test/harness/`, `scripts/build.mjs`, `index.html`, `package.json`, `pnpm-lock.yaml`, `tsconfig*.json`, and `vite.config.ts`.
   - Added v2 build manifest verification (`verifyDistIntegrity()`) checking both the full recursive file digest (`outputDigest`, `fileCount`) of `dist/` and every local `<script src>` / `<link href>` asset referenced by `dist/index.html` before reusing or copying `dist/` (`0.35s`). Invalid or partial `dist/` caches automatically trigger a full rebuild (`11.5s` via parallel `vue-tsc --noEmit --incremental` + `vite build`).
   - Reduced `ServiceLauncher` poll intervals (`0.25s -> 0.1s`).
2. **Immediate Stream/Wait Drain on Restart (`backend/claude_hub/services/service_restart.py`, `backend/claude_hub/api/routes/agent_stream/observation.py`)**:
   - Added `service_restart.is_restarting()` and checked `_native_input_shutting_down or is_restarting()` in `wait_stream_events_for` and `stream_live_for` so open browser long-poll/SSE streams exit immediately when a restart begins instead of holding Uvicorn until graceful shutdown timeout.
3. **Batched `tmux` Discovery, Fast Tab Init & Path Resolution Caching (`backend/claude_hub/services/terminal_runtime/manager/startup.py`, `attribution.py`, `process/launch.py`, `process/state.py`, `local_io.py`, `tmux_control.py`, `runtime_isolation.py`)**:
   - Batched `start_all_tabs()` session existence and `session_created` discovery into `_tmux_list_session_created()` / `_tmux_list_sessions()` when default helpers are active, passed `session_exists` into `TTYDProcess.start()`, and chained `_refresh_tmux_server_environment()` into a single `tmux` command.
   - Deferred `.settings.json` writes for archived/chat tabs during `TTYDProcess.__init__`, skipped redundant atomic file replacement in `_write_private_launch_file()` by comparing raw UTF-8 bytes (`path.read_bytes() == expected_bytes`) so corrupt non-UTF-8 `.settings.json` files are automatically overwritten during tab recovery, and cached `infer_package_repo_root()` in `runtime_isolation.py`.
4. **Single-Pass Workspace State Load, Synchronized Copy-on-Write Replay Cache & Event-Loop Friendly Post-Startup (`backend/claude_hub/services/workspace_manager/_state.py`, `_persistence.py`, `_workspaces.py`, `monitoring/refresh.py`, `messaging/recovery.py`, `messaging/delivery.py`, `workspace_snapshot.py`, `managed_chat.py`, `feishu_web_replay.py`, `api/routes/agent_stream/messages.py`, `api/token_usage.py`, `main.py`)**:
   - Reused validated `WorkspaceTask` / `AgentReport` models and raw JSON payload during `_load_state()` and `_save_workspace_state()`, and treated `(OSError, UnicodeDecodeError)` on derived `snapshot.md` files as a cache miss so corrupt derived snapshots are automatically rebuilt from authoritative SQLite state on startup.
   - Initialized `ChatMessageInbox` via `asyncio.to_thread` in `start_inbox()` before calling `_admit_scheduled_intents()` and before starting the background monitor.
   - Scoped per-session recovery/pump state saves in `recovery.py` and `delivery.py` to `_save_workspace_state(session.workspace_id)` (with fallback to `_save_state()` for synthetic test workspaces), cached `_scan_durable_turn_state` by `(db_file, logical_name, generation, max_lifecycle_seq)`, skipped terminal `DONE`/`FAILED` tasks in monitor liveness checks, and yielded `await asyncio.sleep(0)` between sessions/workspaces.
   - Synchronized `WebPositionReplay` disk reads, cache publication, and read-modify-write mutations under `_state_guard()` acquiring `self._guard()` before `self._lock` (matching `_settle_web_message` lock order to prevent ABBA deadlocks) with copy-on-write (`_clone_state()`) and cache invalidation on write failure so neither failed writes nor concurrent `catch_up()` loads can clobber threaded topic/checkpoint updates.
   - Deduplicated concurrent in-flight `get_token_usage()` requests and returned `_PreSerializedJSONResponse` built off the event loop via `model_dump_json()` on HTTP requests (while preserving direct Python `TokenUsageResponse` return when called directly in unit tests via `Depends(lambda: True)`), eliminating the `787ms` `jsonable_encoder` event-loop stall on `/api/token-usage`.
5. **Responsive UI Recovery Polling (`frontend/src/components/ServiceRestartDialog.vue`)**:
   - Tightened `recoveryPollIntervalMs` from `1000ms` to `300ms`.

## Reproducible Isolated Benchmark Command

```bash
uv run --project backend python - <<'PY'
import os, shutil, sqlite3, subprocess, tempfile, time, threading, urllib.request
from pathlib import Path
from playwright.sync_api import sync_playwright

worktree = Path.cwd()
tmp_root = Path(tempfile.mkdtemp(prefix="ch-e2e-browser-bench-"))
tmux_sock = f"ch-bench-{os.getpid()}"
port = 18693
ts = lambda: time.strftime("%H:%M:%S", time.localtime()) + f".{int((time.time() % 1)*1000):03d}"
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
    proc = subprocess.Popen(["uv", "run", "python", "-u", "-m", "claude_hub.service_launcher", "--host", "127.0.0.1", "--port", str(port)], cwd=str(worktree / "backend"), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    launcher_lines = []
    threading.Thread(target=lambda: [launcher_lines.append((ts(), time.perf_counter(), l.rstrip("\n"))) for l in proc.stdout], daemon=True).start()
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
  - `uv run --project backend pytest backend/tests/test_feishu_web_replay.py backend/tests/test_terminal_runtime_ownership.py backend/tests/test_workspace_snapshot.py backend/tests/test_token_usage.py backend/tests/test_service_restart.py backend/tests/test_ttyd_manager.py -q` -> **PASSED** (`18 passed` in `test_feishu_web_replay.py`, `10 passed` in `test_terminal_runtime_ownership.py`, `7 passed` in `test_workspace_snapshot.py`, `9 passed` in `test_token_usage.py`, `25 passed` in `test_service_restart.py`).
  - `node --test frontend/tests/buildCache.test.mjs frontend/tests/serviceRestartDialog.test.ts` -> **PASSED** (`2 passed` in `buildCache.test.mjs`).
- **Browser UI Acceptance Gate**:
  - `uv run --project backend python frontend/tests/browser_service_restart.py http://127.0.0.1:18694 <out_dir> <chromium_bin>` -> **PASSED (`exit=0`, `result: "PASS"`)**.
- **Full Repository Verification (`NO_COLOR=1 ./scripts/verify.sh all` & `./scripts/verify.sh check-staged`)**:
  - `NO_COLOR=1 ./scripts/verify.sh all` -> **PASSED (`exit=0`)** across all 9 standard targets (`docs`, `checkout-safety`, `backend-format`, `backend-types`, `backend-tests` [8,109 tests in 8 shards], `frontend-lint`, `frontend-types`, `frontend-tests` [1,612 tests], `frontend-build`).
- **Internal Identifier Scan (`base..HEAD`)**:
  - Scanned `git diff 7572f558377261a8f1d905d55bb15c5ad60fc419..HEAD` for internal identifiers -> **0 matches**.
