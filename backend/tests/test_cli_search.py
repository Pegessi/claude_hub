"""Tests for top-level ``claude-hub search`` CLI and removal of legacy ``evo_topic`` hooks."""

from __future__ import annotations

import importlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List

import click
import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from claude_hub.api.search import clear_search_index
from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubClient
from claude_hub.cli.main import cli
from claude_hub.main import app
from claude_hub.models import (
    AgentType,
    ExecutionTarget,
    Workspace,
    WorkspaceTask,
    WorkspaceTaskStatus,
)
from claude_hub.services import ttyd_manager, workspace_manager
from claude_hub.services.agent_stream.providers.guidance import (
    HUB_RUNTIME_GUIDANCE,
    SUBAGENT_HUB_RUNTIME_GUIDANCE,
)
from claude_hub.services.workspace_manager.prompts import get_context_budgets, utf8_byte_len


def _patch_client(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> List[httpx.Request]:
    captured: List[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return handler(request)

    def fake_get_client(ctx: click.Context) -> HubClient:
        return HubClient(base_url="http://testserver", transport=httpx.MockTransport(recording))

    monkeypatch.setattr(cli_main, "get_client", fake_get_client)
    return captured


SAMPLE_SEARCH_RESPONSE: dict[str, Any] = {
    "query": "kvcache",
    "total": 4,
    "elapsed_ms": 6.4,
    "results": [
        {
            "kind": "chat",
            "id": "tab-kv-1",
            "title": "KVCache debug sk-secret1234567890abcd",
            "workspace_id": "ws-evo",
            "workspace_name": "evo_workspace",
            "status": "active",
            "archived": False,
            "branch": "feat/kvcache-v2",
            "snippet": "Hit token Bearer supersecrettoken12345 during P99 benchmark",
            "updated_at": "2026-12-29T08:15:42+00:00",
        },
        {
            "kind": "task",
            "id": "task-kv-9",
            "title": "Optimize FP8 KVCache allocator",
            "workspace_id": "ws-evo",
            "workspace_name": "evo_workspace",
            "status": "pending_approval",
            "branch": "feat/fp8-kvcache",
            "snippet": "Reduced fragmentation by 18% on H100",
            "updated_at": "2026-12-29T07:30:00Z",
        },
        {
            "kind": "link",
            "link_kind": "mr",
            "id": "task:task-kv-9:https://code.example.com/seed/llmserver/-/merge_requests/3976",
            "title": "FP8 KVCache pool compaction",
            "url": "https://code.example.com/seed/llmserver/-/merge_requests/3976",
            "link_ref": "seed/llmserver !3976",
            "mr_state": "opened",
            "mr_ci_status": "passed",
            "workspace_id": "ws-evo",
            "workspace_name": "evo_workspace",
            "branch": "feat/fp8-kvcache",
            "status": "mr",
            "source_kind": "task",
            "source_id": "task-kv-9",
            "source_title": "Optimize FP8 KVCache allocator",
            "related_sources_count": 3,
            "context_snippet": "Compacts paged KVCache blocks with ghp_1234567890abcdefghij1234567890",
            "snippet": "Compacts paged KVCache blocks",
            "updated_at": "2026-12-29T07:25:00+00:00",
        },
        {
            "kind": "link",
            "link_kind": "arena",
            "id": "chat:tab-kv-1:https://arena.example.com/evals/88412",
            "title": "Arena #88412",
            "url": "https://arena.example.com/evals/88412",
            "workspace_id": "ws-evo",
            "workspace_name": "evo_workspace",
            "status": "arena",
            "source_kind": "chat",
            "source_id": "tab-kv-1",
            "source_title": "KVCache debug",
            "related_sources_count": 1,
            "context_snippet": "",
            "snippet": "KVCache debug",
            "updated_at": "2026-12-29T08:10:00+00:00",
        },
    ],
}


def test_search_text_output_formats_chat_task_link_and_masks_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _patch_client(
        monkeypatch,
        lambda req: httpx.Response(200, json=SAMPLE_SEARCH_RESPONSE),
    )
    runner = CliRunner()
    result = runner.invoke(cli, ["search", "kvcache"])
    assert result.exit_code == 0, result.output
    assert len(captured) == 1
    assert captured[0].url.path == "/api/search"
    assert captured[0].url.params["q"] == "kvcache"
    assert captured[0].url.params["scope"] == "all"
    assert captured[0].url.params["include_archived"] == "true"
    assert captured[0].url.params["hot_hours"] == "48.0"
    assert captured[0].url.params["limit"] == "15"
    assert "workspace_id" not in captured[0].url.params

    out = result.output
    assert 'Search "kvcache" (scope=all, 4 hits, 6.4ms):' in out
    # Chat hit
    assert "[chat/active] KVCache debug [REDACTED]" in out
    assert "id=tab-kv-1, updated=2026-12-29 08:15Z, ws=evo_workspace, branch=feat/kvcache-v2" in out
    assert "-> claude-hub tab history tab-kv-1" in out
    # Task hit
    assert "[task/pending_approval] Optimize FP8 KVCache allocator" in out
    assert (
        "id=task-kv-9, updated=2026-12-29 07:30Z, branch=feat/fp8-kvcache, ws=evo_workspace" in out
    )
    assert "Reduced fragmentation by 18% on H100" in out
    assert "-> claude-hub task status task-kv-9 --brief" in out
    # Link hits (MR + Arena)
    assert (
        "[link/mr] FP8 KVCache pool compaction — https://code.example.com/seed/llmserver/-/merge_requests/3976"
        in out
    )
    assert "state=opened, ci=passed" in out
    assert 'linked: task "Optimize FP8 KVCache allocator" (id=task-kv-9, +2 more)' in out
    assert "[link/arena] Arena #88412 — https://arena.example.com/evals/88412" in out
    assert 'linked: chat "KVCache debug" (id=tab-kv-1)' in out

    # Secrets must never leak in human text output
    for raw_secret in (
        "sk-secret1234567890abcd",
        "supersecrettoken12345",
        "ghp_1234567890abcdefghij1234567890",
    ):
        assert raw_secret not in out


def test_search_json_mode_and_option_forwarding(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_client(
        monkeypatch,
        lambda req: httpx.Response(200, json=SAMPLE_SEARCH_RESPONSE),
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "--json",
            "search",
            "  kvcache  ",
            "--scope",
            "TASKS",
            "-w",
            "ws-evo",
            "--no-archived",
            "--hot-hours",
            "24",
            "-n",
            "5",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == SAMPLE_SEARCH_RESPONSE
    assert len(captured) == 1
    params = captured[0].url.params
    assert params["q"] == "kvcache"
    assert params["scope"] == "tasks"
    assert params["workspace_id"] == "ws-evo"
    assert params["include_archived"] == "false"
    assert params["hot_hours"] == "24.0"
    assert params["limit"] == "5"


def test_search_workspace_flag_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_client(
        monkeypatch,
        lambda req: httpx.Response(
            200, json={"query": "x", "total": 0, "elapsed_ms": 0.5, "results": []}
        ),
    )
    runner = CliRunner()
    for flag in ("-w", "--workspace", "--workspace-id"):
        res = runner.invoke(cli, ["search", "x", flag, "ws-123"])
        assert res.exit_code == 0, res.output
    assert [req.url.params["workspace_id"] for req in captured] == ["ws-123", "ws-123", "ws-123"]


def test_search_empty_results_renders_clean_message(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_client(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={"query": "nonexistent", "total": 0, "elapsed_ms": 1.25, "results": []},
        ),
    )
    runner = CliRunner()
    result = runner.invoke(cli, ["search", "nonexistent", "--scope", "links"])
    assert result.exit_code == 0, result.output
    assert 'No matches for "nonexistent" (scope=links, 1.25ms).' in result.output


def test_search_validation_and_http_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()

    # Blank / NUL / overly long queries rejected before making HTTP calls
    called = _patch_client(
        monkeypatch,
        lambda req: httpx.Response(500, json={"detail": "should not be called"}),
    )
    for bad_args in (
        ["search", "   "],
        ["search", "bad\x00query"],
        ["search", "a" * 257],
        ["search", "ok", "--limit", "0"],
        ["search", "ok", "--limit", "101"],
        ["search", "ok", "--scope", "invalid"],
        ["search", "ok", "--hot-hours", "-1"],
    ):
        res = runner.invoke(cli, bad_args)
        assert res.exit_code != 0, bad_args
    assert called == []

    # 404 Workspace not found surfaced cleanly
    _patch_client(
        monkeypatch,
        lambda req: httpx.Response(404, json={"detail": "Workspace not found"}),
    )
    err_res = runner.invoke(cli, ["search", "kvcache", "--workspace-id", "ws-missing"])
    assert err_res.exit_code != 0
    assert "Workspace not found" in err_res.output

    # Transport error surfaced cleanly
    def fail_transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _patch_client(monkeypatch, fail_transport)
    conn_res = runner.invoke(cli, ["search", "kvcache"])
    assert conn_res.exit_code != 0
    assert "Could not connect to Claude Hub" in conn_res.output


def test_search_cli_end_to_end_against_real_api_router(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise ``claude-hub search`` end-to-end against the real FastAPI ``GET /api/search`` route."""
    ws_mod = importlib.import_module("claude_hub.services.workspace_manager")
    ws_const = importlib.import_module("claude_hub.services.workspace_manager._constants")
    ws_persist = importlib.import_module("claude_hub.services.workspace_manager._persistence")
    home = tmp_path / "hub_home"
    state_root = home / "workspaces"
    state_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setattr(ws_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr(ws_const, "STATE_ROOT", state_root)
    monkeypatch.setattr(ws_const, "INDEX_FILE", state_root / "index.json")
    monkeypatch.setattr(ws_persist, "INDEX_FILE", state_root / "index.json")

    orig_ws = dict(workspace_manager.workspaces)
    orig_tasks = dict(workspace_manager.tasks)
    orig_reports = dict(workspace_manager.reports)
    orig_procs = dict(ttyd_manager.processes)
    try:
        clear_search_index()
        workspace_manager.workspaces.clear()
        workspace_manager.tasks.clear()
        workspace_manager.reports.clear()
        ttyd_manager.processes.clear()

        now = datetime.now(timezone.utc)
        ws = Workspace(
            id="ws-search-e2e",
            name="search_demo",
            path=str(tmp_path / "repo"),
            default_branch="main",
            session_prefix="sd",
            target=ExecutionTarget.LOCAL,
            created_at=now,
            updated_at=now,
        )
        workspace_manager.workspaces[ws.id] = ws
        task = WorkspaceTask(
            id="task-search-e2e",
            workspace_id=ws.id,
            title="Implement global search CLI command",
            prompt="Expose https://code.example.com/team/hub/-/merge_requests/4242 in CLI",
            agent_type=AgentType.CLAUDE,
            status=WorkspaceTaskStatus.WORKING,
            worktree_branch="feat/global-search-cli",
            created_at=now,
            updated_at=now,
        )
        workspace_manager.tasks[task.id] = task

        test_client = TestClient(app)

        def asgi_forward(request: httpx.Request) -> httpx.Response:
            resp = test_client.request(
                request.method,
                str(request.url.raw_path.decode("ascii")),
                headers=dict(request.headers),
            )
            headers = {
                k: v
                for k, v in resp.headers.items()
                if k.lower() not in {"content-encoding", "content-length"}
            }
            return httpx.Response(resp.status_code, content=resp.content, headers=headers)

        _patch_client(monkeypatch, asgi_forward)
        runner = CliRunner()

        text_res = runner.invoke(cli, ["search", "4242", "-w", ws.id])
        assert text_res.exit_code == 0, text_res.output
        assert "[task/working] Implement global search CLI command" in text_res.output
        assert "-> claude-hub task status task-search-e2e --brief" in text_res.output
        assert "[link/mr]" in text_res.output
        assert "merge_requests/4242" in text_res.output

        json_res = runner.invoke(cli, ["--json", "search", "4242", "--scope", "links", "-n", "5"])
        assert json_res.exit_code == 0, json_res.output
        payload = json.loads(json_res.output)
        assert payload["query"] == "4242"
        assert payload["total"] == 1
        assert payload["results"][0]["kind"] == "link"
        assert payload["results"][0]["mr_iid"] == "4242"
    finally:
        clear_search_index()
        workspace_manager.workspaces.clear()
        workspace_manager.workspaces.update(orig_ws)
        workspace_manager.tasks.clear()
        workspace_manager.tasks.update(orig_tasks)
        workspace_manager.reports.clear()
        workspace_manager.reports.update(orig_reports)
        ttyd_manager.processes.clear()
        ttyd_manager.processes.update(orig_procs)


def test_runtime_guidance_mentions_search_within_byte_budget_and_evo_topic_removed() -> None:
    budgets = get_context_budgets()
    for guidance in (HUB_RUNTIME_GUIDANCE, SUBAGENT_HUB_RUNTIME_GUIDANCE):
        assert 'claude-hub search "<term>"' in guidance
    assert utf8_byte_len(HUB_RUNTIME_GUIDANCE) <= int(budgets["cli_hub_runtime_guidance_bytes"])
    assert utf8_byte_len(SUBAGENT_HUB_RUNTIME_GUIDANCE) <= int(
        budgets["cli_subagent_runtime_guidance_bytes"]
    )
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("claude_hub.services.evo_topic")
