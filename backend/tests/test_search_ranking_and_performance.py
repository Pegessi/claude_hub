"""Regression & performance tests for Cmd+K global search acceleration, ranking, and rich MR context."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from claude_hub.api import search as search_api
from claude_hub.api import tabs as tabs_api
from claude_hub.main import app
from claude_hub.models import (
    AgentReport,
    AgentReportState,
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
    SessionKind,
    WorkspaceCreate,
    WorkspaceTask,
    WorkspaceTaskStatus,
)
from claude_hub.services import ttyd_manager, workspace_manager
from claude_hub.services.agent_stream import store as stream_store_mod
from claude_hub.services.agent_stream.store import (
    AgentStreamStore,
    read_stream_summaries_batch_sync,
)
from claude_hub.services.demand_patrol.models import MRStateSnapshot
from claude_hub.services.mr_status_cache import mr_status_cache
from claude_hub.services.ttyd_manager import TTYDProcess


def _isolate_search_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import importlib

    ws_mod = importlib.import_module("claude_hub.services.workspace_manager")
    ws_const = importlib.import_module("claude_hub.services.workspace_manager._constants")
    ws_persist = importlib.import_module("claude_hub.services.workspace_manager._persistence")
    home = tmp_path / "hub_home"
    state_root = home / "workspaces"
    home.mkdir(parents=True, exist_ok=True)
    state_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setenv("CLAUDE_HUB_SAFE_PREVIEW", "1")
    monkeypatch.setattr(ws_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr(ws_const, "STATE_ROOT", state_root)
    monkeypatch.setattr(ws_const, "INDEX_FILE", state_root / "index.json")
    monkeypatch.setattr(ws_persist, "INDEX_FILE", state_root / "index.json")
    workspace_manager.workspaces.clear()
    workspace_manager.tasks.clear()
    workspace_manager.sessions.clear()
    workspace_manager.reports.clear()
    ttyd_manager.processes.clear()
    ttyd_manager._tab_order.clear()
    search_api.clear_search_index()
    mr_status_cache.clear()
    tabs_api._DISPLAY_WS_CACHE.clear()
    stream_store_mod._STREAM_SUMMARY_CACHE.clear()
    return home


@pytest.fixture(autouse=True)
def _cleanup_isolated_hub_runtime() -> Iterator[None]:
    """Ensure mock tabs/sessions/caches inserted by this module never leak into subsequent modules."""
    yield
    workspace_manager.workspaces.clear()
    workspace_manager.tasks.clear()
    workspace_manager.sessions.clear()
    workspace_manager.reports.clear()
    ttyd_manager.processes.clear()
    ttyd_manager._tab_order.clear()
    search_api.clear_search_index()
    mr_status_cache.clear()
    tabs_api._DISPLAY_WS_CACHE.clear()
    stream_store_mod._STREAM_SUMMARY_CACHE.clear()


def _make_task(
    *,
    task_id: str,
    workspace_id: str,
    title: str,
    prompt: str = "",
    goal: str | None = None,
    branch: str | None = None,
    status: WorkspaceTaskStatus = WorkspaceTaskStatus.DONE,
    updated_at: datetime,
) -> WorkspaceTask:
    return WorkspaceTask(
        id=task_id,
        workspace_id=workspace_id,
        title=title,
        prompt=prompt,
        goal=goal,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        status=status,
        worktree_branch=branch,
        created_at=updated_at - timedelta(minutes=10),
        updated_at=updated_at,
    )


def _make_report(
    *,
    report_id: str,
    workspace_id: str,
    task_id: str,
    message: str,
    created_at: datetime,
    summary_zh: str | None = None,
    artifact_refs: list[str] | None = None,
) -> AgentReport:
    return AgentReport(
        id=report_id,
        workspace_id=workspace_id,
        task_id=task_id,
        session_id="worker-1",
        state=AgentReportState.COMPLETED,
        message=message,
        summary_zh=summary_zh,
        artifact_refs=artifact_refs or [],
        created_at=created_at,
    )


def _add_tab(
    *,
    tab_id: str,
    name: str,
    cwd: str,
    created_at: datetime,
    archived: bool = False,
    workspace_id: str | None = None,
    workspace_name: str | None = None,
) -> TTYDProcess:
    proc = TTYDProcess(
        tab_id=tab_id,
        name=name,
        port=19000 + (len(ttyd_manager.processes) % 5000),
        cwd=cwd,
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        workspace_id=workspace_id,
        workspace_name=workspace_name,
    )
    proc.created_at = created_at
    proc.last_viewed_at = created_at
    proc.archived = archived
    proc.archived_at = created_at if archived else None
    ttyd_manager.processes[tab_id] = proc
    ttyd_manager._tab_order.append(tab_id)
    return proc


def test_giant_summary_report_does_not_flood_mr_search_and_ranks_tiers_properly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_search_runtime(tmp_path, monkeypatch)
    ws_dir = tmp_path / "ws_seed"
    ws_dir.mkdir()
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="seed_ws", path=str(ws_dir)))
    now = datetime.now(timezone.utc)

    # 1) Giant review report inserted FIRST: mentions "omni" once in a distant intro paragraph
    #    and lists 55 unrelated elastic-infer MRs. None of those 55 MRs should flood results!
    flood_lines = [
        "背景说明：本次盘点覆盖日常调度框架演进（历史上仅在某次评审提过 omni 一次），以下为无关路由 MR 清单：",
        "",
        "### Elastic-Infer 历史 MR 列表",
    ]
    for iid in range(600, 655):
        flood_lines.append(
            f"- [路由权重调整 #{iid}](https://code.byted.org/seed/elastic-infer/merge_requests/{iid}) - 调度器常规优化"
        )
    flood_task = _make_task(
        task_id="task-giant-flood",
        workspace_id=ws.id,
        title="Carbon 深度审视 Dot 整体工作机制与收敛方案",
        prompt="full review",
        updated_at=now,
    )
    workspace_manager.tasks[flood_task.id] = flood_task
    workspace_manager.reports["rep-giant-flood"] = _make_report(
        report_id="rep-giant-flood",
        workspace_id=ws.id,
        task_id=flood_task.id,
        message="\n".join(flood_lines),
        created_at=now,
    )

    # 2) Tier 2 parent-title match with 8 MRs -> capped to 5 per source so it cannot dominate.
    tier2_lines = [
        f"- [子模块改造 {idx}](https://code.byted.org/seed/llmserver/merge_requests/{2000 + idx})"
        for idx in range(8)
    ]
    tier2_task = _make_task(
        task_id="task-omni-umbrella",
        workspace_id=ws.id,
        title="Omni 架构重构追踪",
        prompt="\n".join(tier2_lines),
        branch="feat/omni-arch",
        updated_at=now - timedelta(hours=1),
    )
    workspace_manager.tasks[tier2_task.id] = tier2_task

    # 3) Tier 1 anchor/context match + immediately adjacent unrelated MR (tests zero cross-line bleed).
    tier1_task = _make_task(
        task_id="task-stability",
        workspace_id=ws.id,
        title="推理服务稳定性排查",
        prompt="investigate oom",
        updated_at=now - timedelta(hours=2),
    )
    workspace_manager.tasks[tier1_task.id] = tier1_task
    workspace_manager.reports["rep-stability"] = _make_report(
        report_id="rep-stability",
        workspace_id=ws.id,
        task_id=tier1_task.id,
        message=(
            "- [feat(omni): 修复 KV Cache 内存泄漏](https://code.byted.org/seed/llmserver/merge_requests/3976)"
            " — 解决 omni Prefill OOM\n"
            "- [调整路由权重](https://code.byted.org/seed/elastic-infer/merge_requests/999) — 常规配置更新"
        ),
        created_at=now - timedelta(hours=2),
    )

    # 4) Tier 0 hits: (a) direct URL path match, (b) non-blocking cached MR title/branch/state hit.
    tier0_url_task = _make_task(
        task_id="task-duty",
        workspace_id=ws.id,
        title="每日值班汇总",
        prompt="检查 https://code.byted.org/seed/omni-engine/merge_requests/108",
        updated_at=now - timedelta(hours=5),
    )
    workspace_manager.tasks[tier0_url_task.id] = tier0_url_task

    cached_mr_url = "https://code.byted.org/seed/llmserver/merge_requests/4200"
    tier0_cache_task = _make_task(
        task_id="task-release",
        workspace_id=ws.id,
        title="基础组件发布记录",
        prompt=f"合并清单: {cached_mr_url}",
        updated_at=now - timedelta(hours=3),
    )
    workspace_manager.tasks[tier0_cache_task.id] = tier0_cache_task
    mr_status_cache.seed(
        MRStateSnapshot(
            url=cached_mr_url,
            state="merged",
            ci_status="success",
            title="feat(omni): dynamic batching scheduler",
            source_branch="feat/omni-batch",
        )
    )

    runner_calls: list[Any] = []

    async def _fail_if_network_called(*args: Any, **kwargs: Any) -> Any:
        runner_calls.append((args, kwargs))
        raise AssertionError("Search hot path must never invoke external MR CLI/network probes")

    monkeypatch.setattr(mr_status_cache, "_runner", _fail_if_network_called)

    client = TestClient(app)
    resp = client.get("/api/search", params={"q": "omni", "scope": "links", "limit": "40"})
    assert resp.status_code == 200
    payload = resp.json()
    assert isinstance(payload["elapsed_ms"], float)
    results = payload["results"]

    urls = [item["url"] for item in results]
    # Zero unrelated MRs from the 55-MR flood report or adjacent bullet line!
    assert not any("elastic-infer/merge_requests/6" in url for url in urls)
    assert "https://code.byted.org/seed/elastic-infer/merge_requests/999" not in urls

    # Tier 2 per-source diversity cap keeps at most 5 from task-omni-umbrella.
    tier2_hits = [item for item in results if item["source_id"] == "task-omni-umbrella"]
    assert len(tier2_hits) == 5
    assert all(
        item["match_tier"] == 2 and item["match_reason"] == "source_title" for item in tier2_hits
    )

    # Tier ordering: Tier 0 (!4200 cached title, !108 direct URL) -> Tier 1 (!3976) -> Tier 2 (5 items).
    assert urls[0] == cached_mr_url
    assert urls[1] == "https://code.byted.org/seed/omni-engine/merge_requests/108"
    assert urls[2] == "https://code.byted.org/seed/llmserver/merge_requests/3976"
    assert len(results) == 8

    # Rich fields on cached MR hit (!4200).
    cached_hit = results[0]
    assert cached_hit["title"] == "feat(omni): dynamic batching scheduler"
    assert cached_hit["link_ref"] == "seed/llmserver !4200"
    assert cached_hit["repo"] == "seed/llmserver"
    assert cached_hit["mr_iid"] == "4200"
    assert cached_hit["mr_state"] == "merged"
    assert cached_hit["mr_ci_status"] == "success"
    assert cached_hit["branch"] == "feat/omni-batch"
    assert cached_hit["source_title"] == "基础组件发布记录"
    assert cached_hit["match_tier"] == 0
    assert cached_hit["match_reason"] == "direct"

    # Rich fields on anchor/context hit (!3976).
    ctx_hit = results[2]
    assert ctx_hit["title"] == "feat(omni): 修复 KV Cache 内存泄漏"
    assert ctx_hit["link_ref"] == "seed/llmserver !3976"
    assert "omni" in ctx_hit["context_snippet"].lower()
    assert ctx_hit["source_title"] == "推理服务稳定性排查"
    assert ctx_hit["workspace_name"] == "seed_ws"
    assert ctx_hit["match_tier"] == 1
    assert ctx_hit["match_reason"] == "context"
    assert runner_calls == []

    # scope=all must also prevent giant summary flooding and attach 0 unrelated URLs on flood_task.
    all_resp = client.get("/api/search", params={"q": "omni", "scope": "all", "limit": "40"})
    assert all_resp.status_code == 200
    all_items = all_resp.json()["results"]
    assert not any(
        item["kind"] == "link" and "elastic-infer/merge_requests/6" in item["url"]
        for item in all_items
    )
    flood_task_hit = next(
        (item for item in all_items if item["kind"] == "task" and item["id"] == "task-giant-flood"),
        None,
    )
    if flood_task_hit is not None:
        assert flood_task_hit["urls"] == []

    # Multi-token query pairing parent title + repo ("omni llmserver") must keep umbrella MRs in
    # Tier 2 (capped at 5) and strictly below Tier 0/1 genuine hits (!4200, !3976).
    multi_resp = client.get(
        "/api/search", params={"q": "omni llmserver", "scope": "links", "limit": "40"}
    )
    assert multi_resp.status_code == 200
    multi_results = multi_resp.json()["results"]
    multi_urls = [item["url"] for item in multi_results]
    assert multi_urls[0] == cached_mr_url
    assert multi_urls[1] == "https://code.byted.org/seed/llmserver/merge_requests/3976"
    umbrella_multi = [item for item in multi_results if item["source_id"] == "task-omni-umbrella"]
    assert len(umbrella_multi) == 5
    assert all(item["match_tier"] == 2 for item in umbrella_multi)


def test_link_extraction_markdown_table_heading_chinese_punct_and_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_search_runtime(tmp_path, monkeypatch)
    ws_dir = tmp_path / "ws_eval"
    ws_dir.mkdir()
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="eval_ws", path=str(ws_dir)))
    now = datetime.now(timezone.utc)

    # Task 1: Chinese punctuation right after URL + Markdown table with generic anchor + heading + Arena URL.
    t1 = _make_task(
        task_id="task-fmt-1",
        workspace_id=ws.id,
        title="常规周报",
        prompt="weekly",
        updated_at=now - timedelta(minutes=30),
    )
    workspace_manager.tasks[t1.id] = t1
    workspace_manager.reports["rep-fmt-1"] = _make_report(
        report_id="rep-fmt-1",
        workspace_id=ws.id,
        task_id=t1.id,
        message=(
            "修复 omni 延迟见 https://code.byted.org/seed/llmserver/merge_requests/5001/diffs#note_9，已验证通过。\n\n"
            "| 模块 | 链接 | 状态 |\n"
            "| --- | --- | --- |\n"
            "| Omni-v2 推理加速 | [查看 MR](https://code.byted.org/seed/llmserver/merge_requests/5002) | 已合入 |\n"
            "| 无关监控脚本 | [查看 MR](https://code.byted.org/seed/ops/merge_requests/5003) | 已合入 |\n\n"
            "### Omni Prefill 显存优化\n"
            "MR: https://code.byted.org/seed/llmserver/merge_requests/5004\n\n"
            "- Omni 离线评测基线：https://merlin.byted.org/arena/insight?task_id=88123（P99 达标）\n"
        ),
        created_at=now - timedelta(minutes=30),
    )

    # Chat also references canonical .../merge_requests/5001 -> tests cross-source dedup & related_sources_count!
    _add_tab(
        tab_id="chat-omni-5001",
        name="Omni 5001 压测复盘 https://code.byted.org/seed/llmserver/merge_requests/5001",
        cwd=str(ws_dir),
        created_at=now - timedelta(minutes=5),
        workspace_id=ws.id,
        workspace_name=ws.name,
    )

    client = TestClient(app)
    resp = client.get("/api/search", params={"q": "omni", "scope": "links"})
    assert resp.status_code == 200
    by_url = {item["url"]: item for item in resp.json()["results"]}

    # Chinese punctuation did NOT pollute URL; /diffs#note_9 canonicalized and deduped with chat!
    url_5001 = "https://code.byted.org/seed/llmserver/merge_requests/5001"
    assert url_5001 in by_url
    assert by_url[url_5001]["related_sources_count"] == 2
    assert by_url[url_5001]["link_ref"] == "seed/llmserver !5001"

    # Generic "[查看 MR]" in table row extracted real cell title; adjacent row 5003 did NOT bleed!
    url_5002 = "https://code.byted.org/seed/llmserver/merge_requests/5002"
    assert url_5002 in by_url
    assert "Omni-v2 推理加速" in by_url[url_5002]["title"]
    assert "https://code.byted.org/seed/ops/merge_requests/5003" not in by_url

    # Preceding heading extracted cleanly for bare URL.
    url_5004 = "https://code.byted.org/seed/llmserver/merge_requests/5004"
    assert url_5004 in by_url
    assert by_url[url_5004]["title"] == "Omni Prefill 显存优化"

    # Arena/Insight link parsed with clean ref and Chinese punctuation trimmed.
    arena_url = "https://merlin.byted.org/arena/insight?task_id=88123"
    assert arena_url in by_url
    assert by_url[arena_url]["link_kind"] == "arena"
    assert by_url[arena_url]["status"] == "arena"
    assert by_url[arena_url]["link_ref"] == "Insight #88123"

    # Direct !IID search and multi-token search both find !5001.
    r_iid = client.get("/api/search", params={"q": "!5001", "scope": "links"})
    assert r_iid.status_code == 200
    assert r_iid.json()["results"][0]["url"] == url_5001
    assert r_iid.json()["results"][0]["match_tier"] == 0

    r_multi = client.get("/api/search", params={"q": "omni 5002", "scope": "links"})
    assert r_multi.status_code == 200
    assert r_multi.json()["results"][0]["url"] == url_5002


def test_search_index_invalidation_and_workspace_filter_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_search_runtime(tmp_path, monkeypatch)
    ws_a_dir = tmp_path / "ws_a"
    ws_b_dir = tmp_path / "ws_b"
    ws_a_dir.mkdir()
    ws_b_dir.mkdir()
    ws_a = workspace_manager.create_workspace(WorkspaceCreate(name="alpha", path=str(ws_a_dir)))
    ws_b = workspace_manager.create_workspace(WorkspaceCreate(name="beta", path=str(ws_b_dir)))
    now = datetime.now(timezone.utc)

    t_a = _make_task(
        task_id="t-a",
        workspace_id=ws_a.id,
        title="Alpha initial",
        prompt="see https://code.byted.org/seed/a/merge_requests/11",
        updated_at=now,
    )
    t_b = _make_task(
        task_id="t-b",
        workspace_id=ws_b.id,
        title="Beta omni task",
        prompt="see https://code.byted.org/seed/b/merge_requests/22",
        updated_at=now,
    )
    workspace_manager.tasks[t_a.id] = t_a
    workspace_manager.tasks[t_b.id] = t_b

    client = TestClient(app)

    # Filter by ws_a should not evict ws_b from the shared index.
    r1 = client.get("/api/search", params={"q": "omni", "workspace_id": ws_a.id, "scope": "links"})
    assert r1.json()["results"] == []
    r2 = client.get("/api/search", params={"q": "omni", "workspace_id": ws_b.id, "scope": "links"})
    assert [item["mr_iid"] for item in r2.json()["results"]] == ["22"]

    # In-place task mutation must invalidate immediately.
    t_a.title = "Alpha omni updated"
    r3 = client.get("/api/search", params={"q": "omni", "workspace_id": ws_a.id, "scope": "links"})
    assert [item["mr_iid"] for item in r3.json()["results"]] == ["11"]

    # Report addition & deletion reflect immediately.
    rep = _make_report(
        report_id="rep-a-new",
        workspace_id=ws_a.id,
        task_id=t_a.id,
        message="[omni streaming fix](https://code.byted.org/seed/a/merge_requests/33)",
        created_at=now + timedelta(seconds=5),
    )
    workspace_manager.reports[rep.id] = rep
    r4 = client.get("/api/search", params={"q": "omni", "workspace_id": ws_a.id, "scope": "links"})
    assert {item["mr_iid"] for item in r4.json()["results"]} == {"11", "33"}

    del workspace_manager.reports[rep.id]
    del workspace_manager.tasks[t_a.id]
    r5 = client.get("/api/search", params={"q": "omni", "workspace_id": ws_a.id, "scope": "links"})
    assert r5.json()["results"] == []


def test_display_ws_cache_uses_lru_eviction_and_lazy_search_skips_unrelated_archived_tabs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_search_runtime(tmp_path, monkeypatch)
    ws_dir = tmp_path / "ws_lru"
    ws_dir.mkdir()
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="lru_ws", path=str(ws_dir)))
    now = datetime.now(timezone.utc)

    # 1) Verify _DISPLAY_WS_CACHE evicts LRU entries one-by-one rather than clearing the whole cache.
    monkeypatch.setattr(tabs_api, "_DISPLAY_WS_CACHE_MAX_ENTRIES", 4)
    lookup_calls: list[str] = []

    def fake_find(cwd: str | Path) -> Any:
        lookup_calls.append(str(cwd))
        return ws if str(cwd).endswith("hot") else None

    monkeypatch.setattr(workspace_manager, "find_workspace_for_local_path", fake_find)
    fp = tabs_api._workspaces_cache_fingerprint()

    tabs_api._resolve_display_workspaces_sync({"/p/hot", "/p/1", "/p/2", "/p/3"}, fp)
    assert len(tabs_api._DISPLAY_WS_CACHE) == 4
    # Touch /p/hot to promote it to MRU before adding /p/4 and /p/5.
    tabs_api._resolve_display_workspaces_sync({"/p/hot"}, fp)
    tabs_api._resolve_display_workspaces_sync({"/p/4", "/p/5"}, fp)
    assert len(tabs_api._DISPLAY_WS_CACHE) == 4
    assert (fp, "/p/hot") in tabs_api._DISPLAY_WS_CACHE
    assert lookup_calls.count("/p/hot") == 1

    # 2) Verify /api/search does NOT probe unrelated archived tabs' cwds.
    tabs_api._DISPLAY_WS_CACHE.clear()
    lookup_calls.clear()
    for idx in range(120):
        _add_tab(
            tab_id=f"arch-unrelated-{idx}",
            name=f"unrelated session {idx}",
            cwd=f"/tmp/nonexistent-unrelated-{idx}",
            created_at=now - timedelta(days=idx + 1),
            archived=True,
        )
    _add_tab(
        tab_id="arch-matched",
        name="omni kernel trace",
        cwd="/p/hot",
        created_at=now - timedelta(days=2),
        archived=True,
    )

    client = TestClient(app)
    resp = client.get("/api/search", params={"q": "omni", "scope": "chats"})
    assert resp.status_code == 200
    hits = resp.json()["results"]
    assert len(hits) == 1
    assert hits[0]["id"] == "arch-matched"
    assert hits[0]["workspace_name"] == "lru_ws"
    # Only the matched tab's cwd was probed, zero of the 120 unrelated archived tabs!
    assert lookup_calls == ["/p/hot"]


@pytest.mark.asyncio
async def test_stream_search_and_summary_batch_avoid_full_table_scan_and_cached_dict_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_search_runtime(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)

    # Create 3 SQLite streams: 1 active target + 1 already-matched + 1 unrelated archived stream.
    stores = {
        "target": AgentStreamStore("terminal-tabs", "terminal-tab-target"),
        "matched": AgentStreamStore("terminal-tabs", "terminal-tab-matched"),
        "unrelated": AgentStreamStore("terminal-tabs", "terminal-tab-unrelated"),
    }
    for key, store in stores.items():
        await store.append(
            AgentStreamEvent(
                stream_sequence=0,
                created_at=now,
                type=AgentStreamEventType.TURN_STARTED,
                session_id=store.session_id,
                tab_id=key,
                agent_type=AgentType.CLAUDE,
                turn_id="t1",
                payload={"summary": f"needle-{key}-omni-hit"},
            )
        )

    traced_sql: list[str] = []
    real_connect = sqlite3.connect

    def tracing_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn: sqlite3.Connection = real_connect(*args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr("claude_hub.services.local_storage.sqlite3.connect", tracing_connect)

    # 1) _bounded_stream_content_search must use WHERE name IN (...) and never full-scan streams.
    hits = search_api._bounded_stream_content_search(
        "needle-target-omni",
        {"target": stores["target"].path, "matched": stores["matched"].path},
        already_matched_tab_ids={"matched"},
        limit=5,
    )
    assert "target" in hits
    assert "matched" not in hits
    stream_selects = [sql for sql in traced_sql if "FROM streams" in sql]
    assert stream_selects
    assert all("WHERE name IN" in sql for sql in stream_selects)

    # 2) read_stream_summaries_batch_sync on warm cache must NOT select `dictionary` column!
    targets = {"target": stores["target"].path, "matched": stores["matched"].path}
    first = read_stream_summaries_batch_sync(targets)
    assert first["target"] is not None

    traced_sql.clear()
    second = read_stream_summaries_batch_sync(targets)
    assert second["target"] is not None
    warm_stream_selects = [sql for sql in traced_sql if "FROM streams" in sql]
    assert warm_stream_selects
    assert all("dictionary" not in sql for sql in warm_stream_selects)


def test_scale_and_hot_latency_without_to_schema_avalanche(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_search_runtime(tmp_path, monkeypatch)
    ws_dir = tmp_path / "ws_scale"
    ws_dir.mkdir()
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="scale_ws", path=str(ws_dir)))
    now = datetime.now(timezone.utc)

    # Populate 2,500 archived tabs + 30 active tabs + 800 tasks + 4,000 reports.
    for idx in range(2500):
        _add_tab(
            tab_id=f"arch-{idx}",
            name=f"historical session #{idx}",
            cwd=f"/tmp/stale-wt-{idx}",
            created_at=now - timedelta(hours=idx + 50),
            archived=True,
        )
    for idx in range(30):
        _add_tab(
            tab_id=f"active-{idx}",
            name=f"active chat #{idx}" + (" omni" if idx == 0 else ""),
            cwd=str(ws_dir),
            created_at=now - timedelta(minutes=idx),
            archived=False,
            workspace_id=ws.id,
            workspace_name=ws.name,
        )

    for idx in range(800):
        tid = f"task-{idx}"
        is_omni = idx < 10
        workspace_manager.tasks[tid] = _make_task(
            task_id=tid,
            workspace_id=ws.id,
            title=f"Omni feature #{idx}" if is_omni else f"Routine maintenance #{idx}",
            prompt=(
                f"[Omni PR #{idx}](https://code.byted.org/seed/llmserver/merge_requests/{7000 + idx})"
                if is_omni
                else f"Routine body text {idx}"
            ),
            updated_at=now - timedelta(minutes=idx),
        )
        for rep_i in range(5):
            rid = f"rep-{idx}-{rep_i}"
            workspace_manager.reports[rid] = _make_report(
                report_id=rid,
                workspace_id=ws.id,
                task_id=tid,
                message=(
                    f"Completed step {rep_i} for task {idx}."
                    + (
                        f" Ref https://code.byted.org/seed/other/merge_requests/{90000 + idx * 5 + rep_i}"
                        if rep_i == 0 and idx % 4 == 0
                        else ""
                    )
                ),
                created_at=now - timedelta(minutes=idx),
            )

    def _forbid_to_schema(self: Any) -> Any:
        raise AssertionError("/api/search must not call TTYDProcess.to_schema() across all tabs")

    monkeypatch.setattr(TTYDProcess, "to_schema", _forbid_to_schema)

    client = TestClient(app)
    # Warm up index once: 10 Tier 1 links (7000..7009) + 3 Tier 2 links (idx 0, 4, 8 report refs).
    warm = client.get("/api/search", params={"q": "omni", "scope": "links", "limit": "40"})
    assert warm.status_code == 200
    warm_results = warm.json()["results"]
    assert len(warm_results) == 13
    assert all(item["match_tier"] == 1 for item in warm_results[:10])
    assert all(item["match_tier"] == 2 for item in warm_results[10:])

    latencies_ms: list[float] = []
    for _ in range(8):
        t0 = time.perf_counter()
        r = client.get("/api/search", params={"q": "omni", "scope": "links", "limit": "40"})
        assert r.status_code == 200
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)

    latencies_ms.sort()
    p95_ms = latencies_ms[int(len(latencies_ms) * 0.95) - 1]
    assert p95_ms < 200.0, f"Hot links search P95 too slow: {p95_ms:.1f}ms (all={latencies_ms})"

    # Also verify scope=all completes cleanly without invoking to_schema.
    all_resp = client.get("/api/search", params={"q": "omni", "scope": "all", "limit": "40"})
    assert all_resp.status_code == 200
    all_results = all_resp.json()["results"]
    kinds = {item["kind"] for item in all_results}
    assert kinds == {"chat", "task", "link"}
    chat_row = next(item for item in all_results if item["kind"] == "chat")
    assert chat_row["updated_at"]


def test_anti_bleed_edge_cases_url_boundaries_and_bilingual_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_search_runtime(tmp_path, monkeypatch)
    ws_dir = tmp_path / "ws_edge"
    ws_dir.mkdir()
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="edge_ws", path=str(ws_dir)))
    now = datetime.now(timezone.utc)

    t = _make_task(
        task_id="task-edge",
        workspace_id=ws.id,
        title="常规排查记录",
        prompt="details",
        updated_at=now,
    )
    workspace_manager.tasks[t.id] = t

    long_bullet = "- " + ("无关历史背景说明" * 28) + "，末尾顺带提到 omni 兼容"
    workspace_manager.reports["rep-edge"] = _make_report(
        report_id="rep-edge",
        workspace_id=ws.id,
        task_id=t.id,
        message=(
            # 1) >160-char preceding bullet must NOT bleed into bare URL on next line.
            f"{long_bullet}\n"
            "MR: https://code.byted.org/seed/elastic-infer/merge_requests/901\n\n"
            # 2) Same-line nested bracket anchor must NOT bleed omni into first MR.
            "- [常规路由优化](https://code.byted.org/seed/elastic-infer/merge_requests/902)，"
            "关联 [feat(omni): [P0] fix](https://code.byted.org/seed/llmserver/merge_requests/903)\n"
            # 3) Same-line semicolon-separated bare URLs and multi-URL table cells must NOT bleed.
            "1) 常规路由调整: https://code.byted.org/seed/elastic-infer/merge_requests/904；"
            "2) 修复 omni OOM: https://code.byted.org/seed/llmserver/merge_requests/905\n"
            "| 路由调整 | https://code.byted.org/seed/elastic-infer/merge_requests/906 "
            "| Omni 评测 | https://merlin.byted.org/arena/insight?task_id=907 |\n"
            # 4) Comma-joined MRs, Markdown __url__, GitLab /-/, GitHub /pull/, and Arena redirect.
            "omni 关联: __https://code.byted.org/seed/llmserver/-/merge_requests/908__,"
            "https://github.com/org/omni-repo/pull/909/files\n"
            "Omni 跳转评测: https://merlin.byted.org/arena/eval?redirect=https://code.byted.org/seed/x/merge_requests/910\n"
            # 5) Noise-only table row with omni in URL must fall back to clean link_ref.
            "| 1 | [查看 MR](https://code.byted.org/seed/omni-tools/merge_requests/911) | 已合入 |\n"
            # 6) Repeated MR across English message + Chinese summary_zh preserves both contexts.
            "See [fix kv cache leak](https://code.byted.org/seed/llmserver/merge_requests/912) for details.\n"
        ),
        summary_zh="- [Omni 显存泄漏修复](https://code.byted.org/seed/llmserver/merge_requests/912)",
        created_at=now,
    )

    client = TestClient(app)
    resp = client.get("/api/search", params={"q": "omni", "scope": "links", "limit": "40"})
    assert resp.status_code == 200
    by_url = {item["url"]: item for item in resp.json()["results"]}

    # Zero bleed into any of the unrelated elastic-infer MRs (901, 902, 904, 906)!
    for bad_iid in ("901", "902", "904", "906"):
        assert f"https://code.byted.org/seed/elastic-infer/merge_requests/{bad_iid}" not in by_url

    # Genuine hits parsed cleanly.
    assert "https://code.byted.org/seed/llmserver/merge_requests/903" in by_url
    assert "https://code.byted.org/seed/llmserver/merge_requests/905" in by_url
    assert "https://merlin.byted.org/arena/insight?task_id=907" in by_url

    # __url__ bold wrapper stripped, comma-joined URLs split cleanly, GitLab /-/ & GitHub /pull/ parsed.
    url_908 = "https://code.byted.org/seed/llmserver/-/merge_requests/908"
    url_909 = "https://github.com/org/omni-repo/pull/909"
    assert url_908 in by_url
    assert by_url[url_908]["mr_iid"] == "908"
    assert by_url[url_908]["link_ref"] == "seed/llmserver !908"
    assert url_909 in by_url
    assert by_url[url_909]["mr_iid"] == "909"
    assert by_url[url_909]["link_ref"] == "org/omni-repo #909"

    # Query-embedded MR redirect stays Arena instead of producing broken mr_iid=None entry.
    arena_redirect = "https://merlin.byted.org/arena/eval?redirect=https://code.byted.org/seed/x/merge_requests/910"
    assert arena_redirect in by_url
    assert by_url[arena_redirect]["link_kind"] == "arena"

    # Noise-only table row falls back to clean link_ref rather than "1 · 查看 MR · 已合入".
    url_911 = "https://code.byted.org/seed/omni-tools/merge_requests/911"
    assert url_911 in by_url
    assert by_url[url_911]["title"] == "seed/omni-tools !911"

    # Bilingual repeated MR (!912) matches both English "kv cache" and Chinese "显存泄漏" & "omni".
    url_912 = "https://code.byted.org/seed/llmserver/merge_requests/912"
    assert url_912 in by_url
    r_zh = client.get("/api/search", params={"q": "显存泄漏", "scope": "links"})
    assert any(item["url"] == url_912 for item in r_zh.json()["results"])
    # Symmetric multi-token #IID / !IID works for both GitLab and GitHub.
    r_sym = client.get("/api/search", params={"q": "omni #908", "scope": "links"})
    assert any(item["url"] == url_908 for item in r_sym.json()["results"])
    r_sym2 = client.get("/api/search", params={"q": "omni !909", "scope": "links"})
    assert any(item["url"] == url_909 for item in r_sym2.json()["results"])


@pytest.mark.asyncio
async def test_workspace_filter_does_not_starve_stream_scan_or_archived_summary_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_search_runtime(tmp_path, monkeypatch)
    ws_a_dir = tmp_path / "ws_a"
    ws_b_dir = tmp_path / "ws_b"
    ws_a_dir.mkdir()
    ws_b_dir.mkdir()
    ws_a = workspace_manager.create_workspace(WorkspaceCreate(name="ws_alpha", path=str(ws_a_dir)))
    ws_b = workspace_manager.create_workspace(WorkspaceCreate(name="ws_beta", path=str(ws_b_dir)))
    now = datetime.now(timezone.utc)

    # 1) 5 active unbound tabs in ws_b matching "omni-needle" in title + 1 active tab in ws_a
    #    matching "omni-needle" ONLY in stream content. With limit=5 and workspace_id=ws_a,
    #    ws_b tabs must NOT starve _bounded_stream_content_search!
    for idx in range(5):
        _add_tab(
            tab_id=f"b-active-{idx}",
            name=f"omni-needle beta tab {idx}",
            cwd=str(ws_b_dir),
            created_at=now - timedelta(minutes=idx),
            archived=False,
        )
    _add_tab(
        tab_id="a-stream-hit",
        name="generic alpha session",
        cwd=str(ws_a_dir),
        created_at=now - timedelta(minutes=1),
        archived=False,
        workspace_id=ws_a.id,
        workspace_name=ws_a.name,
    )
    a_store = AgentStreamStore("terminal-tabs", "terminal-tab-a-stream-hit")
    await a_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            created_at=now,
            type=AgentStreamEventType.TURN_STARTED,
            session_id=a_store.session_id,
            tab_id="a-stream-hit",
            agent_type=AgentType.CLAUDE,
            turn_id="t1",
            payload={"summary": "found omni-needle inside alpha stream"},
        )
    )

    client = TestClient(app)
    r_chat = client.get(
        "/api/search",
        params={
            "q": "omni-needle",
            "scope": "chats",
            "workspace_id": ws_a.id,
            "include_archived": "false",
            "limit": "5",
        },
    )
    assert r_chat.status_code == 200
    assert [item["id"] for item in r_chat.json()["results"]] == ["a-stream-hit"]

    # 2) 205 newer unbound archived tabs in ws_b must NOT starve 1 older bound archived tab in ws_a
    #    whose stream excerpt holds MR !9876.
    for idx in range(205):
        _add_tab(
            tab_id=f"b-arch-{idx}",
            name=f"beta archived {idx}",
            cwd=str(ws_b_dir),
            created_at=now - timedelta(hours=idx + 1),
            archived=True,
        )
    _add_tab(
        tab_id="a-arch-mr",
        name="alpha older archived",
        cwd=str(ws_a_dir),
        created_at=now - timedelta(days=30),
        archived=True,
        workspace_id=ws_a.id,
        workspace_name=ws_a.name,
    )
    a_arch_store = AgentStreamStore("terminal-tabs", "terminal-tab-a-arch-mr")
    await a_arch_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            created_at=now - timedelta(days=30),
            type=AgentStreamEventType.TURN_COMPLETED,
            session_id=a_arch_store.session_id,
            tab_id="a-arch-mr",
            agent_type=AgentType.CLAUDE,
            turn_id="t1",
            payload={
                "assistant_text": "Merged https://code.byted.org/seed/llmserver/merge_requests/9876"
            },
        )
    )

    r_arch = client.get(
        "/api/search",
        params={
            "q": "!9876",
            "scope": "links",
            "workspace_id": ws_a.id,
            "include_archived": "true",
        },
    )
    assert r_arch.status_code == 200
    assert any(item["mr_iid"] == "9876" for item in r_arch.json()["results"])
    assert ws_b.id != ws_a.id


@pytest.mark.asyncio
async def test_display_ws_singleflight_stale_while_revalidate_and_probe_budget_warming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_search_runtime(tmp_path, monkeypatch)
    ws_dir = tmp_path / "ws_sf"
    ws_dir.mkdir()
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="sf_ws", path=str(ws_dir)))
    fp = tabs_api._workspaces_cache_fingerprint()

    # 1) Singleflight: concurrent threads resolving the same (fingerprint, cwd) only call find once.
    import asyncio
    import threading

    tabs_api._DISPLAY_WS_CACHE.clear()
    call_count = 0
    enter_barrier = threading.Barrier(4)

    def slow_find(cwd: str | Path) -> Any:
        nonlocal call_count
        call_count += 1
        time.sleep(0.05)
        return ws if str(cwd) == "/sf/shared" else None

    monkeypatch.setattr(workspace_manager, "find_workspace_for_local_path", slow_find)

    def worker() -> dict[str, tuple[str, str] | None]:
        enter_barrier.wait(timeout=2.0)
        return tabs_api._resolve_display_workspaces_sync(["/sf/shared"], fp)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert call_count == 1
    assert tabs_api._DISPLAY_WS_CACHE[(fp, "/sf/shared")][1] == (ws.id, ws.name)

    # 2) Stale-while-revalidate + background warming when probe_budget_seconds expires.
    stale_stamp = time.monotonic() - (tabs_api._DISPLAY_WS_CACHE_TTL_SECONDS + 10.0)
    tabs_api._DISPLAY_WS_CACHE[(fp, "/sf/stale")] = (stale_stamp, (ws.id, "stale_name"))

    warmed: list[str] = []

    def fast_find(cwd: str | Path) -> Any:
        warmed.append(str(cwd))
        return ws

    monkeypatch.setattr(workspace_manager, "find_workspace_for_local_path", fast_find)

    dummy_tab = TTYDProcess(
        tab_id="tab-stale",
        name="stale chat",
        port=7681,
        cwd="/sf/stale",
        created_at=datetime.now(timezone.utc),
    ).to_schema()

    # With probe_budget_seconds=0.0, synchronous probing is skipped, stale value is attached
    # immediately, and background warming refreshes the cache to the current workspace name.
    await tabs_api._attach_display_workspaces([dummy_tab], probe_budget_seconds=0.0)
    assert dummy_tab.display_workspace_id == ws.id
    assert dummy_tab.display_workspace_name == "stale_name"

    if tabs_api._DISPLAY_WS_BG_TASKS:
        await asyncio.gather(*list(tabs_api._DISPLAY_WS_BG_TASKS))
    assert "/sf/stale" in warmed
    assert tabs_api._DISPLAY_WS_CACHE[(fp, "/sf/stale")][1] == (ws.id, ws.name)


def test_search_index_enforces_in_loop_memory_budget_with_immutable_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_search_runtime(tmp_path, monkeypatch)
    ws_dir = tmp_path / "ws_mem"
    ws_dir.mkdir()
    ws = workspace_manager.create_workspace(WorkspaceCreate(name="mem_ws", path=str(ws_dir)))
    now = datetime.now(timezone.utc)

    idx = search_api._TaskReportSearchIndex(max_text_bytes=512)
    t1 = _make_task(task_id="t1", workspace_id=ws.id, title="Memory cap test", updated_at=now)
    reports = {
        f"r-{i}": _make_report(
            report_id=f"r-{i}",
            workspace_id=ws.id,
            task_id="t1",
            message=f"unique-token-{i} " + ("a" * 220),
            created_at=now,
        )
        for i in range(10)
    }
    snap1 = idx.sync_and_snapshot({"t1": t1}, reports, now_ts=now.timestamp())
    assert idx._cached_text_bytes <= 512
    # Snapshot entries are frozen immutable dataclasses (cannot be mutated in-place).
    first_rep = next(iter(snap1[1].values()))
    with pytest.raises(AttributeError):
        setattr(first_rep, "text_folded", None)

    # Evicted reports still retain full search recall via live fallback in _search_snapshot.
    monkeypatch.setattr(search_api, "_SEARCH_INDEX", idx)
    workspace_manager.tasks["t1"] = t1
    workspace_manager.reports.update(reports)
    client = TestClient(app)
    r = client.get("/api/search", params={"q": "unique-token-0", "scope": "tasks"})
    assert r.status_code == 200
    assert [item["id"] for item in r.json()["results"]] == ["t1"]
