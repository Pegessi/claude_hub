"""Exercise both project navigation directions in the real SPA with mock APIs."""

import json
import sys
from pathlib import Path
from urllib.parse import urlparse

from browser_agent_workspace_task_create import CAPABILITIES, WORKSPACES
from browser_lifecycle import BrowserRun, run_browser_main
from browser_sidebar_status import DESKTOP, PHONE, tab
from playwright.async_api import expect


async def main(run: BrowserRun) -> None:
    base = sys.argv[1].rstrip("/")
    parsed = urlparse(base)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port
        in (
            None,
            5173,
            8173,
            10025,
            18183,
        )
    ):
        raise SystemExit("Use an owned loopback review server")
    output = Path(sys.argv[2])
    output.mkdir(parents=True, exist_ok=True)
    ws = WORKSPACES[0]
    auto = dict(workspace_id=ws["id"], workspace_name=ws["name"], project=None, mode="auto")
    original = tab(
        "ordinary", "Decode baseline", cwd=ws["path"], project_link=dict(auto, tab_id="ordinary")
    )
    chats = [original]
    writes = []
    errors = []
    board = dict(
        workspace=ws,
        tasks=[],
        sessions=[],
        reports=[],
        task_lifecycles=[],
        markdown_documents=[],
        snapshot_path=None,
    )
    fixtures = {
        "/api/auth/check": {"auth_required": False, "user": None},
        "/api/workspaces": WORKSPACES,
        "/api/workspaces/ws-1/board": board,
        "/api/workspaces/ws-1/task-capabilities": CAPABILITIES,
        "/api/workspaces/board-overview": dict(board, workspaces=WORKSPACES, attention_counts={}),
        "/api/tabs/chat-projects": [dict(workspace_id=ws["id"], name=ws["name"], projects=[])],
        "/api/tabs/status": [
            dict(
                tab_id="ordinary",
                status="idle",
                status_text="Idle",
                last_reply_excerpt="Candidate v2064 ready",
            )
        ],
        "/api/dot/identity": {"name": "Dot", "avatar": "", "avatar_image": None},
        "/api/feishu/bot/bots": {"bots": [], "pool_revision": 0},
        "/api/models/catalog": {"quota_reserve_percent": 15, "providers": []},
        "/api/env-presets": {"custom_presets": [], "hidden_builtin_ids": []},
        "/api/goals/cross-review-settings": {"settings": {}, "providers": []},
    }

    async def handle(route):
        req = route.request
        url = urlparse(req.url)
        if url.netloc != parsed.netloc or url.scheme != "http":
            return await route.abort()
        path = url.path
        if not path.startswith("/api/"):
            return await route.continue_()
        if path == "/api/tabs" and req.method == "GET":
            body = chats
        elif path == "/api/tabs/ordinary/chat-link" and req.method == "PUT":
            data = req.post_data_json
            writes.append(data)
            body = dict(auto, tab_id="ordinary") | data
            original["project_link"] = body
        elif path == "/api/tabs" and req.method == "POST":
            data = req.post_data_json
            writes.append(data)
            link = dict(auto, tab_id="added") | data["chat_link"]
            body = tab("added", data["name"], cwd=data["cwd"], project_link=link)
            chats.append(body)
        elif path.startswith("/api/tabs/sidebar-preferences"):
            body = {"pinned_tab_ids": []}
        elif path.endswith("/view"):
            body = next(item for item in chats if item["id"] == path.split("/")[-2])
        elif path.endswith("/capabilities"):
            body = {"structured": True, "send_message": True, "agent_type": "cursor"}
        elif path.endswith(("/stream/events", "/wait")):
            body = {"events": [], "next_sequence": 0, "has_more": False, "history_details": []}
        elif path.endswith("/live"):
            return await route.fulfill(content_type="text/event-stream", body=": fixture\n\n")
        elif path.endswith("/messages"):
            body = {"messages": []}
        elif path.endswith("/goal/current"):
            body = None
        elif path in fixtures:
            body = fixtures[path]
        elif path in (
            "/api/tabs/archived",
            "/api/subagents",
            "/api/remote/profiles",
            "/api/workspaces/ws-1/lessons",
        ):
            body = []
        else:
            errors.append(f"{req.method} {path}")
            return await route.fulfill(status=501, body="unmocked")
        await route.fulfill(content_type="application/json", body=json.dumps(body))

    async with run.context(viewport=DESKTOP) as context:
        await context.route_web_socket("**/*", lambda socket: socket.close())
        await context.route("**/*", handle)
        page = await context.new_page()
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        await page.goto(base + "/")
        picker = page.get_by_role("button", name="Change Chat project")
        await picker.click()
        dialog = page.get_by_role("dialog", name="Chat project")
        await dialog.get_by_placeholder("Choose or type a name").fill("130B")
        await dialog.get_by_role("button", name="Save").click()
        await expect(picker).to_contain_text("130B")
        await expect(picker).to_contain_text("Sharing")
        await expect(page.locator('.chat-sidebar__item[data-tab-id="ordinary"]')).to_be_visible()
        await page.locator(".project-strip .workspace-name").click()
        projects = page.locator(".project-chats")
        await projects.locator("summary").click()
        await expect(projects).to_contain_text("130B")
        await expect(projects).to_contain_text("Candidate v2064 ready")
        await projects.get_by_role("button", name="+ New Chat").click()
        await expect(picker).to_contain_text("130B")
        assert (
            writes[1]["chat_link"]
            == writes[0]
            == {
                "mode": "manual",
                "workspace_id": "ws-1",
                "project": "130B",
            }
        )
        assert writes[1]["session_kind"] == "chat" and "workspace_id" not in writes[1]
        assert not writes[1].get("solo_mode")
        await page.locator(".project-strip .workspace-name").click()
        await projects.locator("summary").click()
        await projects.get_by_role("button", name="Decode baseline").click()
        await expect(picker).to_contain_text("130B")
        await page.set_viewport_size(PHONE)
        await picker.click()
        await dialog.get_by_role("button", name="Auto").click()
        await expect(picker).to_contain_text("Link project")
        assert writes[2:] == [{"mode": "auto"}]
        assert not errors, errors
    (output / "report.json").write_text(json.dumps({"result": "PASS", "writes": writes}))


if __name__ == "__main__":
    run_browser_main(main)
