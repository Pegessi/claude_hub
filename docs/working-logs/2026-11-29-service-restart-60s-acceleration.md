# 2026-11-29 — Service Restart >60s Timeline Breakdown & Acceleration

## Context & Goal

Manual UI service restarts ("Build and restart" from the top-right service restart menu) were taking **>60 seconds** (`~61s` wall-clock) before the browser UI reached Ready state. We profiled two production manual restarts from `~/.claude_hub/logs/backend.log` (`12:39:24` and `15:20:07` CST) and benchmarked an isolated copy of the 2.1 GB `storage.sqlite3` database (1,327 tabs, 879 runtime tabs, 51 live tmux sessions, 9 workspaces, 333 tasks, 115 sessions, 1,809 streams, 3.72M stream events) to identify every bottleneck and apply pure-speedup optimizations without weakening readiness or recovery guarantees.

## Phase-by-Phase Wall-Clock Breakdown (Before vs. After)

| Phase | Before (`12:39:24` / `15:20:07` logs + isolated profile) | Root Cause | After (Isolated 2.1 GB State Benchmark) | Speedup |
| --- | --- | --- | --- | --- |
| **1. Launcher Preparation (`uv sync` + `pnpm build`)** | **`18.31s – 18.56s`** (`1.5s` `uv sync` + `17.0s` serial `vue-tsc && vite build`) | Every restart ran `vue-tsc` and `vite build` serially from scratch even when zero frontend files had changed. | **`0.35s`** (cached `pnpm build` + `0.45s` `uv sync`, or **`11.5s`** cold parallel `vue-tsc --noEmit --incremental` + `vite build`) | **`23x` faster** (`18.5s -> 0.8s`) |
| **2. Backend Shutdown (`stop_backend`)** | **`3.62s – 6.12s`** (`3.35s` Uvicorn graceful shutdown timeout + `0.26s–2.77s` lifespan teardown) | Open browser `/stream/wait` long-polls and `/stream/live` SSE streams only checked `_native_input_shutting_down` (flipped inside lifespan `finally:` *after* Uvicorn waited 3.0s for connections to close). | **`2.66s`** (including `quiesce_feishu_websockets`, `capture_interrupted_chats`, and stopping 51 `ttyd` processes; 0s graceful timeout stall) | **`1.4x–2.3x` faster** |
| **3. Python Import + `TTYDManager.__init__` + `WorkspaceManager.__init__`** | **`4.28s – 4.43s`** (`0.38s` `TTYDManager.__init__` + `~3.5s–5.05s` `WorkspaceManager.__init__`) | `TTYDProcess.__init__` wrote `.settings.json` for archived/chat tabs; `WorkspaceManager._load_state()` double-validated all Pydantic models and re-read SQLite `state.json` + re-validated all models again inside `render_workspace_snapshot()`. | **`1.28s`** (`0.076s` `TTYDManager.__init__` + `1.20s` `WorkspaceManager.__init__`) | **`3.4x` faster** |
| **4. `ttyd_manager.start_all_tabs()`** | **`14.30s – 15.20s`** (`10.83s–11.60s` in 879 `tmux has-session` calls + `2.9s–3.1s` in 51 `ttyd` spawns & 102 `has-session` calls + 22 sync `set-environment` calls) | Spawned **879 parallel `tmux has-session` subprocesses** across all saved runtime tabs plus 2 more `has-session` calls per live tab in `TTYDProcess.start()`. | **`1.25s`** (1 batched `_tmux_list_session_created()` call + 1 chained `set-environment` call + 51 `ttyd` spawns) | **`12x` faster** |
| **5. Post-Lifespan Event Loop & Browser Recovery Poll** | **`6.90s – 15.0s`** (`GET /api/system/restart` blocked for `6.9s` after `/health` 200 OK at `15:20:51.5 -> 15:20:58.4`) | `_background_monitor_loop` Pass 1 lazy-loaded `ChatMessageInbox` (`486ms`) on the event loop, scanned durable turn state uncached, rewrote all 9 workspaces, checked liveness on all 333 tasks (including `DONE`/`FAILED`), and `WebPositionReplay` read SQLite synchronously hundreds of times. | **`0.01s`** (`4.0ms` `GET /api/system/restart` + `5.8ms` `GET /api/tabs` + `300ms` dialog poll interval) | **`>50x` faster** |
| **Total Click-to-Ready Wall-Clock** | **`~61.0s`** (`42.48s` launcher + `6.9s` event-loop stall + reload) | Combined serial build, 3s shutdown timeout, >1,000 `tmux` subprocesses, double state validation, and post-lifespan event-loop blocking. | **`13.69s`** (end-to-end `ServiceLauncher.restart()` + `/api/system/restart` + `/api/tabs` on 2.1 GB state copy) | **`4.5x` faster (`-47.3s`)** |

## Key Changes

1. **Frontend Build & Launcher (`frontend/scripts/build.mjs`, `frontend/package.json`, `backend/claude_hub/service_launcher.py`)**:
   - Added SHA-256 content-digest caching over `src/`, `public/`, `index.html`, `package.json`, `pnpm-lock.yaml`, `tsconfig*.json`, and `vite.config.ts`. When unchanged, `pnpm build` reuses or copies `dist/` in `0.35s`. When changed, `vue-tsc --noEmit --incremental` and `vite build` run in parallel (`11.5s`).
   - Reduced `ServiceLauncher` poll intervals (`0.25s -> 0.1s`).
2. **Immediate Stream/Wait Drain on Restart (`backend/claude_hub/services/service_restart.py`, `backend/claude_hub/api/routes/agent_stream/observation.py`)**:
   - Added `service_restart.is_restarting()` and checked `_native_input_shutting_down or is_restarting()` in `wait_stream_events_for` and `stream_live_for`.
3. **Batched `tmux` Discovery & Fast Tab Init (`backend/claude_hub/services/terminal_runtime/manager/startup.py`, `attribution.py`, `process/launch.py`, `process/state.py`, `local_io.py`, `tmux_control.py`)**:
   - Batched `start_all_tabs()` session existence and `session_created` discovery into `_tmux_list_session_created()` / `_tmux_list_sessions()` when default helpers are active, passed `session_exists` into `TTYDProcess.start()`, and chained `_refresh_tmux_server_environment()` into a single `tmux` command.
   - Deferred `.settings.json` writes for archived/chat tabs during `TTYDProcess.__init__` and skipped redundant atomic file replacement in `_write_private_launch_file()`.
4. **Single-Pass Workspace State Load & Event-Loop Friendly Monitor (`backend/claude_hub/services/workspace_manager/_state.py`, `_persistence.py`, `_workspaces.py`, `monitoring/refresh.py`, `workspace_snapshot.py`, `managed_chat.py`, `feishu_web_replay.py`, `main.py`)**:
   - Reused validated `WorkspaceTask` / `AgentReport` models and raw JSON payload during `_load_state()` and `_save_workspace_state()`.
   - Initialized `ChatMessageInbox` via `asyncio.to_thread` in `start_inbox()` before starting the background monitor.
   - Cached `_scan_durable_turn_state` by `(db_file, logical_name, generation, max_lifecycle_seq)`, saved only changed workspaces on session status refresh, skipped terminal `DONE`/`FAILED` tasks in monitor liveness checks, yielded `await asyncio.sleep(0)` between workspaces, and cached `WebPositionReplay` state in memory.
5. **Responsive UI Recovery Polling (`frontend/src/components/ServiceRestartDialog.vue`)**:
   - Tightened `recoveryPollIntervalMs` from `1000ms` to `300ms`.
