"""Tests for the ``feishu`` CLI command group (build-card / parse-action)."""

from __future__ import annotations

import json
from typing import Any, Callable, List

import httpx
import pytest
from click.testing import CliRunner

from claude_hub.cli import main as cli_main
from claude_hub.cli.client import HubClient
from claude_hub.cli.feishu_cards import ACTION_KEY, TOKEN_KEY
from claude_hub.cli.main import cli


def make_client(handler: Callable[[httpx.Request], httpx.Response]) -> HubClient:
    transport = httpx.MockTransport(handler)
    return HubClient(base_url="http://testserver", transport=transport)


def patch_get_client(
    monkeypatch, handler: Callable[[httpx.Request], httpx.Response]
) -> List[httpx.Request]:
    captured: List[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return handler(request)

    monkeypatch.setattr(cli_main, "get_client", lambda ctx: make_client(recording_handler))
    return captured


# -- build-card -------------------------------------------------------------


def test_build_card_approval_has_token() -> None:
    runner = CliRunner()
    result = runner.invoke(
        cli, ["feishu", "build-card", "--kind", "approval", "--title", "T", "--body", "B"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["kind"] == "approval"
    assert payload["token"]  # interactive kinds get a token
    assert "header" in payload["card"]
    # The token is embedded in a control's value per the card contract.
    assert payload["token"] in result.output


def test_build_card_accepts_explicit_token() -> None:
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["feishu", "build-card", "--kind", "approval", "--title", "T", "--token", "fixedtok"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["token"] == "fixedtok"


def test_build_card_needs_input_field_name() -> None:
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["feishu", "build-card", "--kind", "needs_input", "--title", "T", "--field-name", "note"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["kind"] == "needs_input"
    assert "note" in result.output  # the named input field


def test_build_card_status_fetches_board(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/workspaces/ws1/board"
        return httpx.Response(
            200,
            json={
                "tasks": [{"id": "t1", "title": "A", "status": "done"}],
                "sessions": [{"id": "s1", "runtime_status": "idle"}],
                "markdown_documents": [{"id": "doc1", "path": "/state/snapshot.md"}],
                "snapshot_path": "/state/snapshot.md",
            },
        )

    patch_get_client(monkeypatch, handler)
    runner = CliRunner()
    result = runner.invoke(
        cli, ["feishu", "build-card", "--kind", "status", "--workspace-id", "ws1"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["kind"] == "status"
    assert payload["token"] is None  # display kinds carry no token
    assert "tasks: done=1" in result.output
    assert "snapshot" in result.output


def test_build_card_status_requires_workspace_id() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["feishu", "build-card", "--kind", "status"])
    assert result.exit_code != 0
    assert "--workspace-id is required" in result.output


def test_build_card_task_requires_ids() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["feishu", "build-card", "--kind", "task", "--workspace-id", "ws1"])
    assert result.exit_code != 0
    assert "--task-id" in result.output


def test_build_card_new_display_kinds(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/workspaces":
            return httpx.Response(200, json=[{"id": "ws1", "name": "Alpha"}])
        if path == "/api/workspaces/ws1/board":
            return httpx.Response(
                200,
                json={
                    "workspace": {"name": "Alpha"},
                    "tasks": [
                        {
                            "id": "t1",
                            "title": "Fix it",
                            "status": "working",
                            "session_id": "s1",
                            "review_cycle": 1,
                            "reviewed_cycle": 0,
                            "goal_packet": {
                                "objective": "Fix it",
                                "status": "pending_review",
                            },
                        }
                    ],
                    "sessions": [
                        {
                            "id": "s1",
                            "role": "orchestrator",
                            "agent_type": "claude",
                            "runtime_status": "working",
                            "tab_id": "tab9",
                        }
                    ],
                },
            )
        if path == "/api/workspaces/ws1/tasks/t1/reports":
            return httpx.Response(
                200,
                json=[
                    {"state": "working", "message": "old", "created_at": "2026-01-01T00:00:00"},
                    {
                        "state": "completed",
                        "message": "implementation done",
                        "created_at": "2026-01-02T00:00:00",
                        "acceptance_check": [
                            {"criterion": "builds", "status": "passed", "evidence": "pytest"}
                        ],
                    },
                    {
                        "state": "review_passed",
                        "message": "review ok",
                        "created_at": "2026-01-03T00:00:00",
                    },
                ],
            )
        if path == "/api/terminal/history/tab9":
            return httpx.Response(200, json={"history": "line1\nline2"})
        if path == "/api/workspaces/ws1/lessons":
            return httpx.Response(200, json=[{"id": "l1", "title": "Use locks"}])
        if path == "/api/tabs":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "tab9",
                        "name": "Worker",
                        "agent_type": "claude",
                        "target": "local",
                        "cwd": "/repo",
                        "workspace_name": "Alpha",
                    }
                ],
            )
        if path == "/api/tabs/status":
            return httpx.Response(
                200,
                json=[
                    {
                        "tab_id": "tab9",
                        "tab_name": "Worker",
                        "agent_type": "claude",
                        "status": "working",
                        "status_text": "Running",
                        "detail": "editing",
                    }
                ],
            )
        if path == "/api/system/network-access":
            return httpx.Response(
                200,
                json={
                    "hostname": "host1",
                    "addresses": [{"address": "192.168.1.20", "label": "en0"}],
                },
            )
        if path == "/api/filesystem/list":
            assert request.url.params.get("path") == "/repo"
            return httpx.Response(
                200,
                json={
                    "current_path": "/repo",
                    "parent_path": "/",
                    "items": [{"name": "backend", "path": "/repo/backend", "is_dir": True}],
                },
            )
        if path == "/api/remote/profiles":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "devbox",
                        "name": "Dev Box",
                        "ssh_host": "dev.example",
                        "user": "me",
                        "port": 2222,
                        "default_cwd": "~/repo",
                    }
                ],
            )
        if path == "/api/remote/filesystem/list":
            assert request.url.params.get("profile_id") == "devbox"
            assert request.url.params.get("path") == "~/repo"
            return httpx.Response(
                200,
                json={
                    "current_path": "/home/me/repo",
                    "parent_path": "/home/me",
                    "items": [
                        {"name": "README.md", "path": "/home/me/repo/README.md", "is_dir": False}
                    ],
                },
            )
        raise AssertionError(f"unexpected path {path}")

    patch_get_client(monkeypatch, handler)
    runner = CliRunner()
    cases = [
        (["--kind", "workspaces"], "Alpha"),
        (["--kind", "overview", "--workspace-id", "ws1"], "Active tasks"),
        (["--kind", "agents", "--workspace-id", "ws1"], "Orchestrator"),
        (["--kind", "task_detail", "--workspace-id", "ws1", "--task-id", "t1"], "review ok"),
        (["--kind", "reports", "--workspace-id", "ws1", "--task-id", "t1"], "completed"),
        (["--kind", "terminal", "--tab-id", "tab9"], "line2"),
        (["--kind", "lessons", "--workspace-id", "ws1"], "Use locks"),
        (["--kind", "tabs"], "Worker"),
        (["--kind", "tab_status"], "editing"),
        (["--kind", "network"], "192.168.1.20"),
        (["--kind", "filesystem", "--path", "/repo"], "backend"),
        (["--kind", "remote_profiles"], "dev.example"),
        (
            ["--kind", "remote_filesystem", "--remote-profile-id", "devbox", "--path", "~/repo"],
            "README.md",
        ),
        (["--kind", "result", "--title", "API Result", "--body", "ok"], "ok"),
        (["--kind", "action_catalog"], "parse-action"),
    ]
    for args, expected in cases:
        result = runner.invoke(cli, ["feishu", "build-card", *args])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        if "--kind" in args and args[args.index("--kind") + 1] == "task_detail":
            assert payload["token"]
            assert payload["token"] in result.output
            assert "pending_review" in result.output
            assert "acceptance_check" in result.output
            assert "pytest" in result.output
            assert "source completed 2026-01-02T00:00:00" in result.output
        else:
            assert payload["token"] is None
        assert expected in result.output


def test_build_card_new_display_kinds_validate_required_ids() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["feishu", "build-card", "--kind", "overview"])
    assert result.exit_code != 0
    assert "--workspace-id is required for kind=overview" in result.output

    result = runner.invoke(cli, ["feishu", "build-card", "--kind", "task_detail"])
    assert result.exit_code != 0
    assert "--task-id is required for kind=task_detail" in result.output

    result = runner.invoke(cli, ["feishu", "build-card", "--kind", "terminal"])
    assert result.exit_code != 0
    assert "--tab-id is required for kind=terminal" in result.output

    result = runner.invoke(cli, ["feishu", "build-card", "--kind", "remote_filesystem"])
    assert result.exit_code != 0
    assert "--remote-profile-id is required for kind=remote_filesystem" in result.output


# -- parse-action -----------------------------------------------------------


def _callback(token: str = "tok1", action: str = "approve") -> dict:
    return {
        "event": {
            "action": {"value": {TOKEN_KEY: token, ACTION_KEY: action}},
            "operator": {"open_id": "ou_42"},
            "context": {"open_chat_id": "oc_9"},
        }
    }


def test_parse_action_from_argument() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["feishu", "parse-action", json.dumps(_callback())])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["token"] == "tok1"
    assert payload["action"] == "approve"
    assert payload["value"][TOKEN_KEY] == "tok1"
    assert payload["operator_id"] == "ou_42"
    assert payload["chat_id"] == "oc_9"


def test_parse_action_includes_cli_command_when_action_is_mappable() -> None:
    runner = CliRunner()
    callback = _callback("tok1", "terminal")
    callback["event"]["action"]["value"]["tab_id"] = "tab9"
    result = runner.invoke(cli, ["feishu", "parse-action", json.dumps(callback)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["cli_command"] == "claude-hub feishu build-card --kind terminal --tab-id tab9"


def test_parse_action_from_stdin() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["feishu", "parse-action"], input=json.dumps(_callback("t2")))
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["token"] == "t2"


def test_parse_action_foreign_card_exits_1() -> None:
    runner = CliRunner()
    foreign = {"event": {"action": {"value": {"something": "else"}}}}
    result = runner.invoke(cli, ["feishu", "parse-action", json.dumps(foreign)])
    assert result.exit_code == 1
    assert result.output.strip() == "null"


def test_parse_action_invalid_json_errors() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["feishu", "parse-action", "{not json"])
    assert result.exit_code != 0
    assert "invalid JSON" in result.output


def test_parse_action_empty_errors() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["feishu", "parse-action"], input="")
    assert result.exit_code != 0
    assert "no callback payload" in result.output


# -- group wiring -----------------------------------------------------------


def test_feishu_group_commands() -> None:
    from claude_hub.cli.commands.feishu import feishu

    assert set(feishu.commands) == {"build-card", "parse-action", "ai-command", "realtime", "bot"}


def test_feishu_ai_command_cli_subcommands(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else None
        calls.append((req.method, req.url.path, body))
        if req.url.path == "/api/feishu/bot/ai-command/auth-guide":
            return httpx.Response(
                200,
                json={
                    "token_status": {"can_send_as_user": False},
                    "auth_login_command": 'lark-cli auth login --scope "im:message.send_as_user" --no-wait --json',
                    "remediation_steps": ["Step 1"],
                },
            )
        if req.url.path == "/api/feishu/bot/ai-command/dry-run":
            return httpx.Response(
                200,
                json={
                    "dry_run": {
                        "handled": True,
                        "provider": "codex",
                        "model": "gpt-5.4",
                        "reasoning_effort": "xhigh",
                    },
                    "token_status": {"can_send_as_user": True},
                },
            )
        if req.url.path == "/api/feishu/bot/ai-command/import-token":
            return httpx.Response(
                200,
                json={"imported": True, "config": {"enabled": True}},
            )
        return httpx.Response(
            200,
            json={
                "config": {
                    "enabled": True,
                    "provider": (body or {}).get("provider", "claude"),
                    "model": (body or {}).get("model", "example-code-model"),
                    "reasoning_effort": (body or {}).get("reasoning_effort", "high"),
                },
                "token_status": {"can_send_as_user": True},
                "poller_status": {"running": True},
            },
        )

    client = HubClient("http://hub.local", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(cli_main, "get_client", lambda _ctx: client)
    runner = CliRunner()

    res_status = runner.invoke(cli, ["feishu", "ai-command", "status"])
    assert res_status.exit_code == 0, res_status.output
    assert json.loads(res_status.output)["config"]["enabled"] is True

    res_cfg = runner.invoke(
        cli,
        [
            "feishu",
            "ai-command",
            "configure",
            "--enabled",
            "--provider",
            "codex",
            "--model",
            "gpt-5.4",
            "--effort",
            "xhigh",
            "--import-lark-cli",
        ],
    )
    assert res_cfg.exit_code == 0, res_cfg.output
    cfg_out = json.loads(res_cfg.output)
    assert cfg_out["config"]["provider"] == "codex"
    assert cfg_out["config"]["model"] == "gpt-5.4"
    assert cfg_out["config"]["reasoning_effort"] == "xhigh"

    res_dry = runner.invoke(
        cli,
        [
            "feishu",
            "ai-command",
            "dry-run",
            "/ai --provider codex --model gpt-5.4 --effort xhigh review !4045",
            "--context",
            "https://git.example.invalid/example/project/merge_requests/4045 commit 2a0bab453f",
        ],
    )
    assert res_dry.exit_code == 0, res_dry.output
    assert json.loads(res_dry.output)["dry_run"]["provider"] == "codex"

    res_guide = runner.invoke(cli, ["feishu", "ai-command", "auth-guide"])
    assert res_guide.exit_code == 0, res_guide.output
    assert "im:message.send_as_user" in json.loads(res_guide.output)["auth_login_command"]
    assert len(calls) == 5


def test_realtime_execution_cli_reads_and_updates(monkeypatch) -> None:
    captured = patch_get_client(
        monkeypatch, lambda _request: httpx.Response(200, json={"config": {}})
    )
    runner = CliRunner()
    assert runner.invoke(cli, ["feishu", "realtime"]).exit_code == 0
    assert captured[-1].method == "GET"
    result = runner.invoke(
        cli,
        [
            "feishu",
            "realtime",
            "--provider",
            "codex",
            "--model",
            "fast-model",
            "--reasoning-effort",
            "high",
            "--workspace-id",
            "ws-test",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured[-1].url.path == "/api/feishu/bot/realtime-events"
    assert captured[-1].method == "PATCH"
    assert json.loads(captured[-1].content) == {
        "provider": "codex",
        "model": "fast-model",
        "reasoning_effort": "high",
        "workspace_id": "ws-test",
    }


def test_feishu_bot_cli_list_configure_and_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that an AI agent can create/configure a Feishu Bot (credentials,
    per_channel mode, shared system_prompt via flag or stdin file, workspace_id,
    and group binding) without manually tracking CAS expected_revision."""
    state: dict[str, Any] = {"pool_revision": 1, "bots": []}
    calls: list[tuple[str, str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else None
        calls.append((req.method, req.url.path, body))
        if req.method == "GET" and req.url.path == "/api/feishu/bot/bots":
            return httpx.Response(
                200,
                json={
                    "pool_revision": state["pool_revision"],
                    "bots": state["bots"],
                    "pool_editable": True,
                    "deprecated_env": [],
                    "focus_bot_id": state["bots"][0]["bot_id"] if state["bots"] else None,
                },
            )
        if req.method == "POST" and req.url.path == "/api/feishu/bot/bots":
            assert body is not None
            bot = {
                "bot_id": "bot-evals-1",
                "name": body["name"],
                "app_id": body["app_id"],
                "mode": "single",
                "system_prompt": None,
                "workspace_id": None,
                "enabled": True,
                "revision": 0,
                "generation": 0,
                "bindings": [],
                "binding": None,
            }
            state["bots"] = [bot]
            state["pool_revision"] += 1
            return httpx.Response(
                200,
                json={
                    "pool_revision": state["pool_revision"],
                    "bots": state["bots"],
                    "pool_editable": True,
                    "deprecated_env": [],
                    "focus_bot_id": "bot-evals-1",
                },
            )
        if req.method == "PATCH" and req.url.path == "/api/feishu/bot/bots/bot-evals-1":
            assert body is not None
            bot = state["bots"][0]
            assert body["expected_revision"] == bot["revision"]
            for key in ("name", "enabled", "mode", "system_prompt", "workspace_id"):
                if key in body:
                    bot[key] = body[key]
            bot["revision"] += 1
            state["pool_revision"] += 1
            return httpx.Response(
                200,
                json={
                    "pool_revision": state["pool_revision"],
                    "bots": state["bots"],
                    "pool_editable": True,
                    "deprecated_env": [],
                    "focus_bot_id": "bot-evals-1",
                },
            )
        if (
            req.method == "POST"
            and req.url.path == "/api/feishu/bot/bots/bot-evals-1/bindings/group"
        ):
            assert body is not None
            bot = state["bots"][0]
            assert body["expected_revision"] == bot["revision"]
            binding = {
                "pairing_id": "pair-grp-1",
                "tab_id": "auto-tab-1",
                "chat_id": body["chat_id"],
                "chat_type": "group",
                "chat_name": "Evals Group",
            }
            bot["bindings"].append(binding)
            bot["binding"] = bot["bindings"][0]
            bot["revision"] += 1
            state["pool_revision"] += 1
            return httpx.Response(
                200,
                json={
                    "pool_revision": state["pool_revision"],
                    "bots": state["bots"],
                    "pool_editable": True,
                    "deprecated_env": [],
                    "focus_bot_id": "bot-evals-1",
                },
            )
        if req.method == "GET" and req.url.path == "/api/feishu/bot/bots/bot-evals-1/chats":
            return httpx.Response(
                200,
                json={
                    "chats": [{"chat_id": "oc_evals_grp", "name": "Evals Group"}],
                    "revision": state["bots"][0]["revision"],
                },
            )
        return httpx.Response(404, json={"detail": "not_found"})

    patch_get_client(monkeypatch, handler)
    runner = CliRunner()

    # 1. One-shot create + set per_channel + set system_prompt + set workspace_id + bind group!
    res = runner.invoke(
        cli,
        [
            "feishu",
            "bot",
            "configure",
            "--name",
            "Evals Bot",
            "--app-id",
            "cli_evals_123",
            "--app-secret",
            "sec_evals_456",
            "--mode",
            "per_channel",
            "--sp",
            "你是 Evals 启动助手，默认使用 run-llmserver-trial。",
            "--workspace-id",
            "ws-evals",
            "--bind-group",
            "oc_evals_grp",
        ],
    )
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["bot"]["bot_id"] == "bot-evals-1"
    assert out["bot"]["mode"] == "per_channel"
    assert out["bot"]["system_prompt"] == "你是 Evals 启动助手，默认使用 run-llmserver-trial。"
    assert out["bot"]["workspace_id"] == "ws-evals"
    assert out["bot"]["bindings"][0]["chat_id"] == "oc_evals_grp"

    # 2. Update system_prompt from stdin (--sp-file -) on the existing Bot without passing --bot-id.
    res_sp = runner.invoke(
        cli,
        ["feishu", "bot", "configure", "--sp-file", "-"],
        input="Updated multi-line Evals SP from stdin\n",
    )
    assert res_sp.exit_code == 0, res_sp.output
    assert (
        json.loads(res_sp.output)["bot"]["system_prompt"]
        == "Updated multi-line Evals SP from stdin"
    )

    # 3. List groups and list bots.
    res_groups = runner.invoke(cli, ["feishu", "bot", "groups"])
    assert res_groups.exit_code == 0, res_groups.output
    assert json.loads(res_groups.output)["chats"][0]["chat_id"] == "oc_evals_grp"

    res_list = runner.invoke(cli, ["feishu", "bot", "list"])
    assert res_list.exit_code == 0, res_list.output
    assert len(json.loads(res_list.output)["bots"]) == 1

    # 4. Conflicting --tab-id on an already-bound group is rejected before any write.
    before_calls = len(calls)
    res_conflict_tab = runner.invoke(
        cli,
        ["feishu", "bot", "configure", "--bind-group", "oc_evals_grp", "--tab-id", "other-tab"],
    )
    assert res_conflict_tab.exit_code != 0
    assert "already bound to tab" in res_conflict_tab.output
    assert len(calls) == before_calls + 1  # only GET /bots

    # 5. Missing explicit --bot-id is rejected even when --app-id and --app-secret are passed.
    res_missing_id = runner.invoke(
        cli,
        [
            "feishu",
            "bot",
            "configure",
            "--bot-id",
            "does-not-exist",
            "--app-id",
            "cli_new",
            "--app-secret",
            "sec_new",
        ],
    )
    assert res_missing_id.exit_code != 0
    assert "not found in pool" in res_missing_id.output

    # 6. Single-mode group bind without --tab-id or over-long SP is rejected before creating or rotating secrets.
    before_calls = len(calls)
    res_single_no_tab = runner.invoke(
        cli,
        [
            "feishu",
            "bot",
            "configure",
            "--app-id",
            "cli_single",
            "--app-secret",
            "sec_single",
            "--bind-group",
            "oc_grp_2",
        ],
    )
    assert res_single_no_tab.exit_code != 0
    assert "requires --tab-id" in res_single_no_tab.output
    assert len(calls) == before_calls + 1  # only GET /bots, no POST /bots

    # 7. Ambiguous duplicate --name is rejected before any mutation.
    state["bots"].append(
        {
            "bot_id": "bot-evals-2",
            "name": "Evals Bot",
            "app_id": "cli_evals_999",
            "mode": "per_channel",
            "system_prompt": None,
            "workspace_id": None,
            "enabled": True,
            "revision": 0,
            "generation": 0,
            "bindings": [],
            "binding": None,
        }
    )
    res_ambig = runner.invoke(
        cli,
        ["feishu", "bot", "configure", "--name", "Evals Bot", "--disabled"],
    )
    assert res_ambig.exit_code != 0
    assert "Multiple Bots match name" in res_ambig.output
