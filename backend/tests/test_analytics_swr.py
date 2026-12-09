"""Tests for persistent Stale-While-Revalidate (SWR) snapshots, single-pass timing bundle, and prewarm."""

from __future__ import annotations

import asyncio
import importlib
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest
from httpx import ASGITransport, AsyncClient

from claude_hub.auth.dependencies import get_current_user
from claude_hub.main import app
from claude_hub.models import (
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
    User,
)
from claude_hub.services import analytics_swr_cache as swr_mod
from claude_hub.services import token_usage_enrichment as enr_mod
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.local_storage import write_document
from claude_hub.services.session_timing_worker import shutdown_analytics_workers
from claude_hub.services.token_usage_local_stores import _read_codex_file_details


async def _seed_isolated_analytics_runtime(
    hub_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    turns_day1: int = 2,
    turns_day2: int = 3,
    day1: datetime = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc),
    day2: datetime = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc),
) -> None:
    empty_home = hub_home.parent / "fake_user_home"
    empty_home.mkdir(parents=True, exist_ok=True)
    hub_dir = hub_home.parent / "isolated_hub_runtime"
    hub_dir.mkdir(parents=True, exist_ok=True)
    ws_root = hub_dir / "workspaces"
    ws_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("CODEX_HOME", str(empty_home / ".codex"))
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(hub_dir))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(ws_root))
    monkeypatch.setenv("CLAUDE_HUB_ENABLE_ANALYTICS_SWR", "1")
    monkeypatch.setenv("CLAUDE_HUB_FORCE_ISOLATED_WORKER", "1")
    monkeypatch.setenv("CLAUDE_HUB_DISABLE_SWR_PREWARM", "1")

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", ws_root)

    tab_id = "tab-swr-1"
    write_document(
        hub_dir / "tabs.json",
        {
            "tabs": {
                tab_id: {
                    "id": tab_id,
                    "name": "SWR Analytics Chat",
                    "agent_type": "maso",
                    "cwd": "/tmp/ws",
                    "archived": False,
                }
            }
        },
    )
    session_id = f"terminal-tab-{tab_id}"
    store = AgentStreamStore("terminal-tabs", session_id)
    seq = 1
    schedules = [(day1, turns_day1, "d1"), (day2, turns_day2, "d2")]
    for base_dt, count, tag in schedules:
        for idx in range(count):
            t0 = base_dt + timedelta(minutes=idx * 3)
            tid = f"turn-{tag}-{idx}"
            for ev in (
                AgentStreamEvent(
                    stream_sequence=seq,
                    session_id=session_id,
                    tab_id=tab_id,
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
                    tab_id=tab_id,
                    agent_type=AgentType.MASO,
                    type=AgentStreamEventType.TOOL_CALL_STARTED,
                    run_epoch=1,
                    turn_id=tid,
                    call_id=f"call-{tag}-{idx}",
                    created_at=t0 + timedelta(seconds=1),
                    payload={"name": "exec", "args": {"code": f"echo {tag}-{idx}"}},
                ),
                AgentStreamEvent(
                    stream_sequence=seq + 2,
                    session_id=session_id,
                    tab_id=tab_id,
                    agent_type=AgentType.MASO,
                    type=AgentStreamEventType.TOOL_CALL_COMPLETED,
                    run_epoch=1,
                    turn_id=tid,
                    call_id=f"call-{tag}-{idx}",
                    created_at=t0 + timedelta(seconds=5),
                    payload={"name": "exec", "status": "completed"},
                ),
                AgentStreamEvent(
                    stream_sequence=seq + 3,
                    session_id=session_id,
                    tab_id=tab_id,
                    agent_type=AgentType.MASO,
                    type=AgentStreamEventType.TURN_COMPLETED,
                    run_epoch=1,
                    turn_id=tid,
                    created_at=t0 + timedelta(seconds=8),
                    payload={
                        "status": "completed",
                        "model": "deepseek-v3.2",
                        "usage": {
                            "input_tokens": 2000,
                            "cached_tokens": 1500,
                            "output_tokens": 200,
                        },
                    },
                ),
            ):
                await store.append(ev)
            seq += 4


async def _append_extra_turn(tab_id: str, seq_start: int, when: datetime, label: str) -> None:
    session_id = f"terminal-tab-{tab_id}"
    store = AgentStreamStore("terminal-tabs", session_id)
    await store.append(
        AgentStreamEvent(
            stream_sequence=seq_start,
            session_id=session_id,
            tab_id=tab_id,
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_STARTED,
            run_epoch=1,
            turn_id=f"turn-{label}",
            created_at=when,
            payload={"mode": "default", "metadata": {"origin": "web"}},
        )
    )
    await store.append(
        AgentStreamEvent(
            stream_sequence=seq_start + 1,
            session_id=session_id,
            tab_id=tab_id,
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_COMPLETED,
            run_epoch=1,
            turn_id=f"turn-{label}",
            created_at=when + timedelta(seconds=4),
            payload={
                "status": "completed",
                "model": "deepseek-v3.2",
                "usage": {"input_tokens": 4000, "cached_tokens": 3000, "output_tokens": 400},
            },
        )
    )


@pytest.mark.asyncio
async def test_persistent_swr_snapshots_survive_restart_revalidate_in_background_and_coalesce_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_utc = datetime.now(timezone.utc)
    yesterday_utc = now_utc - timedelta(days=1)
    await _seed_isolated_analytics_runtime(
        tmp_path / "seed_a",
        monkeypatch,
        turns_day1=2,
        turns_day2=3,
        day1=yesterday_utc,
        day2=now_utc - timedelta(minutes=20),
    )
    swr_mod.clear_memory_swr_cache()
    hub_dir = swr_mod.resolve_runtime_home()

    worker_calls: List[str] = []
    real_run_worker = swr_mod.run_isolated_analytics_job

    async def tracked_worker(op: str, params: Dict[str, Any], **kwargs: Any) -> bytes:
        worker_calls.append(f"{op}:{params.get('time_range') or params.get('days')}")
        return await real_run_worker(op, params, **kwargs)

    monkeypatch.setattr(swr_mod, "run_isolated_analytics_job", tracked_worker)
    monkeypatch.setattr("claude_hub.api.timing.run_isolated_analytics_job", tracked_worker)
    monkeypatch.setattr("claude_hub.api.token_usage.run_isolated_analytics_job", tracked_worker)

    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="u-swr", name="SWR Tester", email="swr@example.test"
    )
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Cold token-usage request for 7d computes once and projects all 4 range snapshots to disk
            r_tu_7d = await client.get("/api/token-usage?range=7d&tz=UTC")
            assert r_tu_7d.status_code == 200
            tu_7d = r_tu_7d.json()
            assert tu_7d["time_range"] == "7d"
            assert tu_7d["total_turns"] == 5
            assert worker_calls == ["token_usage:7d"]

            # Switching to today / 30d / all hits projected SWR snapshots immediately with ZERO worker calls
            for rng, expected_turns in (("today", 3), ("30d", 5), ("all", 5)):
                t0 = time.perf_counter()
                r_projected = await client.get(f"/api/token-usage?range={rng}&tz=UTC")
                dt_ms = (time.perf_counter() - t0) * 1000.0
                assert r_projected.status_code == 200
                assert r_projected.json()["time_range"] == rng
                assert r_projected.json()["total_turns"] == expected_turns
                assert dt_ms < 50.0
            assert worker_calls == ["token_usage:7d"]

            # 2. Concurrent cold requests to /overview, /insights, and /compare coalesce onto ONE timing_bundle pass
            worker_calls.clear()
            r_ov, r_ins, r_cmp = await asyncio.gather(
                client.get("/api/timing/overview?range=7d&tz=UTC"),
                client.get("/api/timing/insights?range=7d&tz=UTC"),
                client.get("/api/timing/compare?days=7&tz=UTC"),
            )
            assert r_ov.status_code == 200
            assert r_ins.status_code == 200
            assert r_cmp.status_code == 200
            assert r_ov.json()["turns_total"] == 5
            assert r_ins.json()["turns_scanned"] == 5
            assert r_cmp.json()["after"]["turns"] == 5
            assert worker_calls == ["timing_bundle:7d"]

            # /api/timing/bundle?range=7d is also warm from the same single-pass projection
            t0 = time.perf_counter()
            r_bundle = await client.get("/api/timing/bundle?range=7d&tz=UTC")
            bundle_hit_ms = (time.perf_counter() - t0) * 1000.0
            assert r_bundle.status_code == 200
            bundle_doc = r_bundle.json()
            assert bundle_doc["overview"]["turns_total"] == 5
            assert bundle_doc["insights"]["turns_scanned"] == 5
            assert bundle_doc["compare"]["after"]["turns"] == 5
            assert bundle_hit_ms < 50.0
            assert worker_calls == ["timing_bundle:7d"]

            # Verify persistent .swr snapshot files exist under <runtime_home>/cache/analytics_swr
            swr_files = list((hub_dir / "cache" / "analytics_swr").glob("*.swr"))
            assert len(swr_files) >= 8

            # 3. Simulate backend restart (clear L1 memory cache): disk snapshots serve in ms with 0 worker runs
            swr_mod.clear_memory_swr_cache()
            worker_calls.clear()
            t0 = time.perf_counter()
            r_tu_disk = await client.get("/api/token-usage?range=7d&tz=UTC")
            r_bd_disk = await client.get("/api/timing/bundle?range=7d&tz=UTC")
            restart_ms = (time.perf_counter() - t0) * 1000.0
            assert r_tu_disk.status_code == 200 and r_tu_disk.json()["total_turns"] == 5
            assert r_bd_disk.status_code == 200 and r_bd_disk.json()["overview"]["turns_total"] == 5
            assert worker_calls == []
            assert restart_ms < 60.0

            # 4. Append a 6th turn and expire snapshot TTL -> non-refresh returns stale snapshot (5 turns) immediately
            # while triggering background single-flight revalidation that updates cache to 6 turns
            await _append_extra_turn("tab-swr-1", 21, now_utc - timedelta(minutes=2), "bg-6")
            b_key = swr_mod.timing_bundle_key(
                norm_range="7d",
                provider_norm=None,
                include_automated=False,
                tz_label="UTC",
            )
            old_entry = swr_mod._read_snapshot_fast(b_key)
            assert old_entry is not None
            stale_entry = swr_mod.SwrSnapshotEntry(
                body=old_entry.body,
                saved_at=time.time() - 600.0,
                local_date=old_entry.local_date,
            )
            swr_mod._write_disk_snapshot_sync(b_key, stale_entry)
            swr_mod.clear_memory_swr_cache()

            t0 = time.perf_counter()
            r_stale_first, r_stale_second = await asyncio.gather(
                client.get("/api/timing/bundle?range=7d&tz=UTC"),
                client.get("/api/timing/bundle?range=7d&tz=UTC"),
            )
            stale_serve_ms = (time.perf_counter() - t0) * 1000.0
            assert r_stale_first.status_code == 200
            assert r_stale_first.json()["overview"]["turns_total"] == 5
            assert r_stale_second.json()["overview"]["turns_total"] == 5
            assert stale_serve_ms < 60.0

            # Wait for single-flight background revalidation to finish
            check = r_stale_first
            for _ in range(100):
                await asyncio.sleep(0.05)
                check = await client.get("/api/timing/bundle?range=7d&tz=UTC")
                if check.json()["overview"]["turns_total"] == 6:
                    break
            assert check.json()["overview"]["turns_total"] == 6
            assert worker_calls == ["timing_bundle:7d"]

            # 5. Explicit refresh=true forces immediate blocking recomputation (7th turn visible right away)
            worker_calls.clear()
            await _append_extra_turn("tab-swr-1", 23, now_utc - timedelta(minutes=1), "force-7")
            r_force = await client.get("/api/timing/bundle?range=7d&tz=UTC&refresh=true")
            assert r_force.status_code == 200
            assert r_force.json()["overview"]["turns_total"] == 7
            assert worker_calls == ["timing_bundle:7d"]
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        await swr_mod.shutdown_analytics_swr()
        await shutdown_analytics_workers()


@pytest.mark.asyncio
async def test_prewarm_standard_windows_and_incremental_dedup_cross_day_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_utc = datetime.now(timezone.utc)
    await _seed_isolated_analytics_runtime(
        tmp_path / "seed_b",
        monkeypatch,
        turns_day1=1,
        turns_day2=2,
        day1=now_utc - timedelta(days=1),
        day2=now_utc - timedelta(minutes=10),
    )
    swr_mod.clear_memory_swr_cache()
    try:
        await swr_mod.prewarm_standard_analytics_windows(initial_delay_s=0.0)
        _, tz_label = swr_mod.resolve_usage_timezone(None, None)
        for rng in ("7d", "today", "30d", "all"):
            tu_k = swr_mod.token_usage_key_for_range(
                norm_range=rng,
                workspace_id=None,
                chat_id=None,
                task_id=None,
                include_archived=True,
                tz_label=tz_label,
            )
            bd_k = swr_mod.timing_bundle_key(
                norm_range=rng,
                provider_norm=None,
                include_automated=False,
                tz_label=tz_label,
            )
            assert swr_mod._read_disk_snapshot_sync(tu_k) is not None, rng
            assert swr_mod._read_disk_snapshot_sync(bd_k) is not None, rng
    finally:
        await swr_mod.shutdown_analytics_swr()
        await shutdown_analytics_workers()

    # Verify underlying per-file (mtime_ns, size, crc) incremental cache, (thread_id, message_id)
    # authoritative deduplication, and cross-day per-message timestamps remain strictly intact.
    fake_home = Path.home()
    enr_mod._CLAUDE_JSONL_INDEX_CACHE = (0.0, {}, {})
    enr_mod._CLAUDE_FILE_MESSAGES_CACHE.clear()
    enr_mod._CLAUDE_SESSION_TURNS_CACHE.clear()
    enr_mod._CODEX_JSONL_INDEX_CACHE = (0.0, {})
    enr_mod._CODEX_FILE_DETAILS_CACHE.clear()

    # 1. Claude JSONL with streaming duplicate message_id + cross-midnight second message
    claude_sid = "11111111-2222-4333-8444-555555555555"
    claude_proj = fake_home / ".claude" / "projects" / "demo"
    claude_proj.mkdir(parents=True, exist_ok=True)
    claude_jsonl = claude_proj / f"{claude_sid}.jsonl"
    claude_lines = [
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-12-08T23:55:00Z",
                "message": {
                    "id": "msg_dup_1",
                    "model": "claude-sonnet-4-6",
                    "usage": {
                        "input_tokens": 1000,
                        "cache_read_input_tokens": 600,
                        "output_tokens": 20,
                    },
                },
            }
        ),
        # Final streaming frame for the same message_id replaces partial output instead of double counting
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-12-08T23:55:05Z",
                "message": {
                    "id": "msg_dup_1",
                    "model": "claude-sonnet-4-6",
                    "usage": {
                        "input_tokens": 1000,
                        "cache_read_input_tokens": 600,
                        "output_tokens": 150,
                    },
                },
            }
        ),
        json.dumps({"type": "result", "timestamp": "2026-12-08T23:55:06Z"}),
        # Second turn after midnight UTC in the same JSONL file keeps its own 2026-12-09 date
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-12-09T00:15:00Z",
                "message": {
                    "id": "msg_day2_1",
                    "model": "claude-sonnet-4-6",
                    "usage": {
                        "input_tokens": 2000,
                        "cache_read_input_tokens": 1200,
                        "output_tokens": 300,
                    },
                },
            }
        ),
        json.dumps({"type": "result", "timestamp": "2026-12-09T00:15:02Z"}),
    ]
    claude_jsonl.write_text("\n".join(claude_lines) + "\n", encoding="utf-8")

    # 2. Codex rollout JSONL with duplicate cumulative reading + cross-midnight second turn
    codex_sid = "019b0000-1111-7222-8333-444455556666"
    codex_dir = fake_home / ".codex" / "sessions" / "2026" / "12" / "08"
    codex_dir.mkdir(parents=True, exist_ok=True)
    codex_jsonl = codex_dir / f"rollout-2026-12-08T23-50-00-{codex_sid}.jsonl"
    codex_lines = [
        json.dumps(
            {
                "timestamp": "2026-12-08T23:50:00Z",
                "type": "session_meta",
                "payload": {"id": codex_sid, "cwd": "/tmp/ws"},
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-12-08T23:55:00Z",
                "type": "turn_context",
                "payload": {"model": "gpt-5.4"},
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-12-08T23:56:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 1000,
                            "cached_input_tokens": 500,
                            "output_tokens": 100,
                            "reasoning_output_tokens": 0,
                            "total_tokens": 1100,
                        }
                    },
                },
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-12-08T23:56:01Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 1000,
                            "cached_input_tokens": 500,
                            "output_tokens": 100,
                            "reasoning_output_tokens": 0,
                            "total_tokens": 1100,
                        }
                    },
                },
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-12-09T00:10:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 3000,
                            "cached_input_tokens": 1500,
                            "output_tokens": 300,
                            "reasoning_output_tokens": 0,
                            "total_tokens": 3300,
                        }
                    },
                },
            }
        ),
    ]
    codex_jsonl.write_text("\n".join(codex_lines) + "\n", encoding="utf-8")

    enr_mod.compute_local_enrichment_fingerprint()
    c_turns, _, _ = enr_mod._read_claude_jsonl_turns(claude_sid, None)
    assert len(c_turns) == 2
    assert c_turns[0].main_usage.output == 150  # deduplicated msg_dup_1 (not 20 + 150)
    assert [str(t.created_at)[:10] for t in c_turns] == ["2026-12-08", "2026-12-09"]
    assert str(claude_jsonl) in {k.split("|")[0] for k in enr_mod._CLAUDE_FILE_MESSAGES_CACHE}

    *_, codex_deltas = _read_codex_file_details(codex_sid)
    assert len(codex_deltas) == 2
    assert [str(ts)[:10] for ts, _, _ in codex_deltas] == ["2026-12-08", "2026-12-09"]
    assert f"{codex_jsonl}:{codex_sid}" in enr_mod._CODEX_FILE_DETAILS_CACHE
