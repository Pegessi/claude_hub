"""Tests for out-of-process worker isolation, cancellation safety, pipe framing, and sidecar rollups."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List

import pytest

from claude_hub.api.timing import get_timing_overview
from claude_hub.api.token_usage import get_token_usage
from claude_hub.models import (
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
    TimingOverviewReport,
    TokenUsageResponse,
    User,
)
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.local_storage import storage_location, write_document
from claude_hub.services.session_timing import (
    _STREAM_PARSED_CACHE,
    analyze_timing_overview_sync,
)
from claude_hub.services.session_timing_forensics import analyze_forensic_insights_sync
from claude_hub.services.session_timing_worker import (
    IsolatedWorkerError,
    get_inflight_jobs,
    run_isolated_analytics_job,
    shutdown_analytics_workers,
)


async def _seed_hub_db(
    hub_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stream_suffix: str = "tab-iso-1",
    turn_count: int = 3,
    marker: str = "alpha",
) -> Path:
    hub_home.mkdir(parents=True, exist_ok=True)
    ws_root = hub_home / "workspaces"
    ws_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(hub_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(ws_root))
    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", ws_root)
    monkeypatch.setattr("claude_hub.services.token_usage.local_maso_candidates", lambda: [])

    write_document(
        hub_home / "tabs.json",
        {
            "tabs": {
                stream_suffix: {
                    "id": stream_suffix,
                    "name": f"Iso Chat {marker}",
                    "agent_type": "maso",
                    "cwd": "/tmp/ws",
                    "archived": False,
                }
            }
        },
    )
    session_id = f"terminal-tab-{stream_suffix}"
    store = AgentStreamStore("terminal-tabs", session_id)
    base_dt = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
    seq = 1
    events: List[AgentStreamEvent] = []
    for idx in range(turn_count):
        t0 = base_dt + timedelta(minutes=idx * 2)
        tid = f"turn-{marker}-{idx}"
        events.extend(
            [
                AgentStreamEvent(
                    stream_sequence=seq,
                    session_id=session_id,
                    tab_id=stream_suffix,
                    agent_type=AgentType.MASO,
                    type=AgentStreamEventType.TURN_STARTED,
                    run_epoch=1,
                    turn_id=tid,
                    created_at=t0,
                    payload={"mode": "default", "metadata": {"origin": "web"}},
                ),
                AgentStreamEvent(
                    stream_sequence=seq + 1,
                    session_id=session_id,
                    tab_id=stream_suffix,
                    agent_type=AgentType.MASO,
                    type=AgentStreamEventType.TOOL_CALL_STARTED,
                    run_epoch=1,
                    turn_id=tid,
                    call_id=f"c-{idx}",
                    created_at=t0 + timedelta(seconds=2),
                    payload={"name": "exec", "args": {"code": f"echo {marker}"}},
                ),
                AgentStreamEvent(
                    stream_sequence=seq + 2,
                    session_id=session_id,
                    tab_id=stream_suffix,
                    agent_type=AgentType.MASO,
                    type=AgentStreamEventType.TOOL_CALL_COMPLETED,
                    run_epoch=1,
                    turn_id=tid,
                    call_id=f"c-{idx}",
                    created_at=t0 + timedelta(seconds=26),
                    payload={
                        "name": "exec",
                        "status": "error",
                        "error": f"SyntaxError: Unexpected identifier ({marker})",
                    },
                ),
                AgentStreamEvent(
                    stream_sequence=seq + 3,
                    session_id=session_id,
                    tab_id=stream_suffix,
                    agent_type=AgentType.MASO,
                    type=AgentStreamEventType.TURN_COMPLETED,
                    run_epoch=1,
                    turn_id=tid,
                    created_at=t0 + timedelta(seconds=30),
                    payload={
                        "status": "completed",
                        "usage": {
                            "input_tokens": 1000,
                            "cached_tokens": 800,
                            "output_tokens": 100,
                        },
                    },
                ),
            ]
        )
        seq += 4
    for ev in events:
        await store.append(ev)

    db_file, _ = storage_location(hub_home / "tabs.json")
    return db_file


@pytest.mark.asyncio
async def test_sidecar_rollup_persistence_invalidation_and_min_seq_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_home = tmp_path / "hub_home"
    db_file = await _seed_hub_db(hub_home, monkeypatch, turn_count=2, marker="v1")

    ov1 = analyze_timing_overview_sync(
        time_range="7d", as_of_date="2026-12-09", tz="UTC", db_path=db_file
    )
    ins1 = analyze_forensic_insights_sync(
        time_range="7d", as_of_date="2026-12-09", tz="UTC", db_path=db_file
    )
    assert ov1.turns_total == 2
    assert ins1.turns_scanned == 2

    rollup_files = list((hub_home / "cache").glob("timing_rollups_v1_*.sqlite3"))
    assert len(rollup_files) == 1

    # Simulate cold backend restart by clearing in-memory parsed cache: rollup DB serves exact parity
    _STREAM_PARSED_CACHE.clear()
    ov1_warm = analyze_timing_overview_sync(
        time_range="7d", as_of_date="2026-12-09", tz="UTC", db_path=db_file
    )
    ins1_warm = analyze_forensic_insights_sync(
        time_range="7d", as_of_date="2026-12-09", tz="UTC", db_path=db_file
    )
    assert ov1_warm.turns_total == ov1.turns_total
    assert ov1_warm.phases.model_dump() == ov1.phases.model_dump()
    assert ins1_warm.turns_scanned == ins1.turns_scanned
    assert len(ins1_warm.slow_commands) == len(ins1.slow_commands)

    # Append a turn reusing an earlier turn_id ("turn-v1-0") in a newer date window (2026-12-09):
    # analyze_forensic_insights_sync(today) must enforce seq >= min_seq_turn and not break on old seq!
    store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-iso-1")
    t_today = datetime(2026, 12, 9, 11, 0, 0, tzinfo=timezone.utc)
    await store.append(
        AgentStreamEvent(
            stream_sequence=9,
            session_id="terminal-tab-tab-iso-1",
            tab_id="tab-iso-1",
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_STARTED,
            run_epoch=2,
            turn_id="turn-v1-0",
            created_at=t_today,
            payload={"mode": "default", "metadata": {"origin": "web"}},
        )
    )
    await store.append(
        AgentStreamEvent(
            stream_sequence=10,
            session_id="terminal-tab-tab-iso-1",
            tab_id="tab-iso-1",
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TOOL_CALL_STARTED,
            run_epoch=2,
            turn_id="turn-v1-0",
            call_id="c-epoch2",
            created_at=t_today + timedelta(seconds=1),
            payload={"name": "exec", "args": {"code": "echo epoch2_slow_marker"}},
        )
    )
    await store.append(
        AgentStreamEvent(
            stream_sequence=11,
            session_id="terminal-tab-tab-iso-1",
            tab_id="tab-iso-1",
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TOOL_CALL_COMPLETED,
            run_epoch=2,
            turn_id="turn-v1-0",
            call_id="c-epoch2",
            created_at=t_today + timedelta(seconds=25),
            payload={"name": "exec", "status": "completed"},
        )
    )
    await store.append(
        AgentStreamEvent(
            stream_sequence=12,
            session_id="terminal-tab-tab-iso-1",
            tab_id="tab-iso-1",
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_COMPLETED,
            run_epoch=2,
            turn_id="turn-v1-0",
            created_at=t_today + timedelta(seconds=26),
            payload={"status": "completed"},
        )
    )
    _STREAM_PARSED_CACHE.clear()
    ins_today = analyze_forensic_insights_sync(
        time_range="today", as_of_date="2026-12-09", tz="UTC", db_path=db_file
    )
    assert ins_today.turns_scanned == 1
    assert any("epoch2_slow_marker" in sc.cmd for sc in ins_today.slow_commands)

    # Recreate DB at the SAME path with SAME stream_id & SAME max_seq (2 turns) but DIFFERENT payload:
    # blake2s(last_body) must invalidate stale rollup entry!
    for p in hub_home.glob("storage.sqlite3*"):
        p.unlink(missing_ok=True)
    await _seed_hub_db(hub_home, monkeypatch, turn_count=2, marker="v2_rebuilt")
    _STREAM_PARSED_CACHE.clear()
    ins3 = analyze_forensic_insights_sync(
        time_range="7d", as_of_date="2026-12-09", tz="UTC", db_path=db_file
    )
    assert ins3.turns_scanned == 2
    assert any("v2_rebuilt" in sc.cmd for sc in ins3.slow_commands)


@pytest.mark.asyncio
async def test_isolated_worker_cancellation_invariants_and_pipe_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_home = tmp_path / "hub_iso"
    monkeypatch.setenv("CLAUDE_HUB_KEEP_WORKER_POOL", "1")
    monkeypatch.setenv("CLAUDE_HUB_FORCE_ISOLATED_WORKER", "1")
    await _seed_hub_db(hub_home, monkeypatch, turn_count=4, marker="storm")

    lags_ms: List[float] = []
    stop = False

    async def jitter_probe() -> None:
        nxt = time.perf_counter() + 0.005
        while not stop:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            lags_ms.append(max(0.0, (now - nxt) * 1000.0))
            nxt = now + 0.005

    probe = asyncio.create_task(jitter_probe())
    try:
        # 1. Pipe protocol hardening: stray stdout/fd1 writes + 128 KiB (>64 KiB pipe buffer) stderr writes
        noisy_raw = await run_isolated_analytics_job(
            "_test_noisy_worker",
            {"emit_stdout_noise": True, "stderr_kb": 128, "marker": "pipe_ok"},
            domain="timing",
            coalesce=False,
        )
        assert json.loads(noisy_raw) == {"ok": True, "marker": "pipe_ok"}

        # 2. [P0] Cancelling a QUEUED request on the same domain must NOT kill Request #1's active proc!
        req1 = asyncio.create_task(
            run_isolated_analytics_job(
                "_test_noisy_worker",
                {"sleep_s": 0.25, "marker": "owner_1"},
                domain="timing",
            )
        )
        await asyncio.sleep(0.05)  # req1 now owns pool._sem and is sleeping in child proc
        req2_queued = asyncio.create_task(
            run_isolated_analytics_job(
                "_test_noisy_worker",
                {"sleep_s": 0.05, "marker": "queued_2"},
                domain="timing",
            )
        )
        await asyncio.sleep(0.02)  # req2_queued is suspended waiting on pool._sem
        req2_queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await req2_queued
        # req1 MUST succeed without IncompleteReadError / HTTP 500!
        res1 = await req1
        assert json.loads(res1) == {"ok": True, "marker": "owner_1"}

        # 3. [P1-1a] Partial waiter cancellation on coalesced job: waiter A cancels, waiter B succeeds
        w_a = asyncio.create_task(
            run_isolated_analytics_job(
                "_test_noisy_worker",
                {"sleep_s": 0.15, "marker": "shared"},
                domain="timing",
            )
        )
        w_b = asyncio.create_task(
            run_isolated_analytics_job(
                "_test_noisy_worker",
                {"sleep_s": 0.15, "marker": "shared"},
                domain="timing",
            )
        )
        await asyncio.sleep(0.03)
        w_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w_a
        assert json.loads(await w_b) == {"ok": True, "marker": "shared"}

        # 4. [P1-1b] Sole waiter cancellation + immediate F5 retry on identical scope_key must succeed!
        sole = asyncio.create_task(
            run_isolated_analytics_job(
                "_test_noisy_worker",
                {"sleep_s": 0.40, "marker": "reload_same_key"},
                domain="timing",
            )
        )
        await asyncio.sleep(0.05)
        active_inflight = list(get_inflight_jobs().values())
        old_pid = (
            active_inflight[0].proc.pid if active_inflight and active_inflight[0].proc else None
        )
        sole.cancel()
        # Immediately fire retry BEFORE awaiting sole's teardown completion
        retry_same = asyncio.create_task(
            run_isolated_analytics_job(
                "_test_noisy_worker",
                {"sleep_s": 0.40, "marker": "reload_same_key"},
                domain="timing",
            )
        )
        with pytest.raises(asyncio.CancelledError):
            await sole
        # Old child PID was killed and reaped, while retry_same spawns a fresh worker and succeeds!
        if old_pid is not None:
            with pytest.raises(ProcessLookupError):
                os.kill(old_pid, 0)
        # Cancel retry_same quickly after verifying it attached to a fresh live worker
        await asyncio.sleep(0.05)
        retry_same.cancel()
        with pytest.raises(asyncio.CancelledError):
            await retry_same

        # 5. 10x concurrent multi-endpoint storm + timeout recovery
        out = await asyncio.gather(
            *[
                run_isolated_analytics_job(
                    "timing_overview",
                    {"time_range": "7d", "as_of_date": "2026-12-09", "tz": "UTC"},
                    domain="timing",
                )
                for _ in range(4)
            ],
            *[
                run_isolated_analytics_job(
                    "timing_insights",
                    {"time_range": "7d", "as_of_date": "2026-12-09", "tz": "UTC"},
                    domain="timing",
                )
                for _ in range(3)
            ],
            *[
                run_isolated_analytics_job(
                    "token_usage",
                    {"time_range": "7d", "as_of_date": "2026-12-09", "tz": "UTC"},
                    domain="token_usage",
                )
                for _ in range(3)
            ],
        )
        assert len(out) == 10
        assert json.loads(out[0])["turns_total"] == 4
        assert json.loads(out[4])["turns_scanned"] == 4
        assert "totals" in json.loads(out[7])
        assert get_inflight_jobs() == {}

        with pytest.raises(IsolatedWorkerError) as exc_info:
            await run_isolated_analytics_job(
                "timing_compare",
                {"days": 7, "as_of_date": "2026-12-09", "tz": "UTC"},
                domain="timing",
                coalesce=False,
                timeout_s=0.0001,
            )
        assert exc_info.value.status_code == 504

        # 6. [P1-3] Direct Python endpoint calls unwrap FieldInfo defaults and honor fast_json=False
        user = User(open_id="u-iso", name="Iso", email="iso@example.com")
        direct_ov = await get_timing_overview(
            as_of_date="2026-12-09", tz="UTC", current_user=user, fast_json=False
        )
        assert isinstance(direct_ov, TimingOverviewReport)
        assert direct_ov.turns_total == 4

        direct_tok = await get_token_usage(
            as_of_date="2026-12-09", tz="UTC", current_user=user, fast_json=False
        )
        assert isinstance(direct_tok, TokenUsageResponse)
        assert direct_tok.time_range == "all"
        assert len(direct_tok.by_chat) == 1
    finally:
        stop = True
        await probe
        await shutdown_analytics_workers()

    assert max(lags_ms or [0.0]) < 30.0
