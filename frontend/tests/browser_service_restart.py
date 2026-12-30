"""Exercise restart choices and observation recovery in the actual SPA.

python tests/browser_service_restart.py <owned-loopback-url> <new-output-dir> <browser>
All APIs are fixtures; no real service restart or provider executes here.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.async_api import expect

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_lifecycle import BrowserRun, run_browser_main  # noqa: E402
from chat_mock_routes import try_fulfill_ambient_chat_api  # noqa: E402

TAB = "restart-chat"
NOW = "2026-10-15T08:00:00Z"


def event(sequence: int, kind: str, payload: dict, turn: str) -> dict:
    return {
        "stream_sequence": sequence,
        "session_id": f"terminal-tab-{TAB}",
        "tab_id": TAB,
        "agent_type": "cursor",
        "type": kind,
        "turn_id": turn,
        "message_id": f"{turn}:user" if kind == "turn_started" else turn,
        "payload": payload,
        "created_at": NOW,
        "redacted": False,
    }


async def main(browser_run: BrowserRun) -> None:
    base = sys.argv[1].rstrip("/")
    parsed_base = urlparse(base)
    if (
        parsed_base.scheme != "http"
        or parsed_base.hostname not in {"127.0.0.1", "::1"}
        or parsed_base.port in {None, 5173, 8173, 10025, 18183}
        or parsed_base.username is not None
        or parsed_base.password is not None
        or parsed_base.path not in {"", "/"}
        or parsed_base.query
        or parsed_base.fragment
    ):
        raise SystemExit("Use an owned numeric-loopback review server")
    output = Path(sys.argv[2]).resolve()
    tabs = [
        {
            "id": TAB,
            "name": "Restart Chat",
            "cwd": "/fixture/project",
            "agent_type": "cursor",
            "session_kind": "chat",
            "port": 0,
            "is_active": True,
            "created_at": NOW,
        }
    ]
    events = [
        event(0, "turn_started", {"summary": "Work in progress", "mode": "default"}, "old"),
        event(1, "text_delta", {"text": "Working before restart"}, "old"),
    ]
    instance = "instance-0"
    operation = None
    polls = 0
    outage = False
    failures = 0
    posts: list[dict] = []
    quota_release = asyncio.Event()
    quota_requests: list[dict] = []
    antigravity_refreshes = 0
    report: dict = {
        "result": "FAIL",
        "api_requests": [],
        "unknown_requests": [],
        "blocked_external_requests": [],
        "blocked_websockets": [],
        "page_errors": [],
        "restart_posts": posts,
        "quota_requests": quota_requests,
        "screenshots": [],
        "boundary": "Actual Vue/Pinia/Chat observer with mocked APIs; no backend/provider/restart executes.",
    }
    failure = None
    page = None
    async with browser_run.context(
        viewport={"width": 1280, "height": 900},
        launch_args=["--disable-background-networking"],
    ) as context:
        try:

            async def block_socket(socket):
                report["blocked_websockets"].append(socket.url)
                await socket.close(code=1000, reason="restart UI fixtures")

            async def route_all(route):
                nonlocal operation, instance, polls, outage, failures, antigravity_refreshes
                request = route.request
                parsed = urlparse(request.url)
                if (parsed.scheme, parsed.netloc) != (
                    parsed_base.scheme,
                    parsed_base.netloc,
                ):
                    report["blocked_external_requests"].append(request.url)
                    await route.abort("blockedbyclient")
                    return
                path = parsed.path
                if not path.startswith("/api/"):
                    await route.continue_()
                    return
                if await try_fulfill_ambient_chat_api(route, request.method, path):
                    return
                report["api_requests"].append([request.method, path])
                if path == "/api/auth/check":
                    body = {"auth_required": False, "user": None}
                elif (
                    request.method == "GET"
                    and path.startswith("/api/workspaces/tabs/")
                    and path.endswith("/messages")
                ):
                    body = {"messages": []}
                elif path == "/api/tabs":
                    body = tabs
                elif path in {"/api/tabs/status", "/api/tabs/archived"}:
                    body = []
                elif path.startswith("/api/tabs/sidebar-preferences"):
                    body = {"pinned_tab_ids": []}
                elif path == "/api/env-presets":
                    body = {"custom_presets": [], "hidden_builtin_ids": []}
                elif path == "/api/feishu/bot/bots":
                    body = {
                        "pool_revision": 0,
                        "bots": [],
                        "pool_editable": True,
                        "deprecated_env": [],
                        "focus_bot_id": None,
                    }
                elif path.endswith("/capabilities"):
                    body = {
                        "structured": True,
                        "send_message": True,
                        "supports_goals": False,
                        "supports_images": False,
                        "agent_type": "cursor",
                        "supports_mode_switch": False,
                    }
                elif path.endswith("/events") or path.endswith("/wait"):
                    if path.endswith("/wait"):
                        if outage:
                            failures += 1
                            if failures <= 8:
                                await route.fulfill(status=503, body="restarting")
                                return
                            outage = False
                            events.extend(
                                [
                                    event(
                                        2,
                                        "turn_completed",
                                        {"status": "cancelled"},
                                        "old",
                                    ),
                                    event(
                                        3,
                                        "turn_started",
                                        {
                                            "summary": "Please continue.",
                                            "mode": "default",
                                            "metadata": {"origin": "restart_continuation"},
                                        },
                                        "continued",
                                    ),
                                    event(
                                        4,
                                        "text_delta",
                                        {"text": "Recovered after restart"},
                                        "continued",
                                    ),
                                    event(
                                        5,
                                        "turn_completed",
                                        {"status": "completed"},
                                        "continued",
                                    ),
                                ]
                            )
                        since = json.loads(request.post_data or "{}").get("since_sequence", -1)
                        await asyncio.sleep(0.1)
                    else:
                        since = int(parse_qs(parsed.query).get("since_sequence", ["-1"])[0])
                    rows = [item for item in events if item["stream_sequence"] > since]
                    body = {
                        "events": rows,
                        "next_sequence": rows[-1]["stream_sequence"] if rows else since,
                        "has_more": False,
                    }
                elif path.endswith("/live"):
                    await route.fulfill(
                        status=200,
                        content_type="text/event-stream",
                        body=": fixture\n\n",
                    )
                    return
                elif path == "/api/system/restart":
                    if request.method == "POST":
                        payload = json.loads(request.post_data or "{}")
                        posts.append(payload)
                        assert request.headers.get("x-claude-hub-restart") == "1"
                        operation = {
                            "id": payload["request_id"],
                            "instance_id": instance,
                            "status": "preparing",
                            "message": "Preparing service",
                            "resume_running_chats": payload["resume_running_chats"],
                        }
                        polls = 0
                        if len(posts) == 1:
                            outage = True
                            # The request was accepted, but the response was lost.
                            await route.abort("connectionreset")
                            return
                    elif operation is not None:
                        polls += 1
                        if polls >= 3:
                            instance = f"instance-{len(posts)}"
                            operation.update(status="succeeded", message="Back online")
                            if operation["resume_running_chats"]:
                                operation["continuation"] = {
                                    "total": 1,
                                    "pending": int(polls == 3),
                                    "started": int(polls > 3),
                                    "skipped": 0,
                                    "attention": 0,
                                }
                    body = {
                        "instance_id": instance,
                        "available": True,
                        "reason": "",
                        "operation": operation,
                    }
                elif path.endswith("/goal/current"):
                    body = None
                elif path.endswith("/view"):
                    body = {"ok": True}
                elif "network" in path:
                    body = {"hostname": "fixture", "addresses": []}
                elif path == "/api/dot/identity" and request.method == "GET":
                    # The Dot launcher in the tab bar reads Dot's name and avatar.
                    body = {"name": "Dot", "avatar": "", "avatar_image": None}
                elif path == "/api/goals/cross-review-settings" and request.method == "GET":
                    body = {
                        "settings": {
                            "preferred_candidates": [],
                            "lightweight_candidates": [],
                            "quota_reserve_percent": 15,
                            "push_remote_branch": False,
                            "default_preset": "cross_review_slim",
                        },
                        "providers": [],
                    }
                elif path == "/api/token-usage" and request.method == "GET":
                    body = {
                        "generated_at": NOW,
                        "totals": {
                            "input": 0,
                            "output": 0,
                            "cached_input": 0,
                            "reasoning": 0,
                            "total": 0,
                        },
                        "by_model": [],
                        "by_tab": [],
                        "by_task": [],
                        "by_subagent": [],
                        "daily_series": [],
                        "today": {
                            "date": "2026-10-15",
                            "totals": {
                                "input": 0,
                                "output": 0,
                                "cached_input": 0,
                                "reasoning": 0,
                                "total": 0,
                            },
                        },
                    }
                elif path == "/api/quota" and request.method == "GET":
                    query = parse_qs(parsed.query)
                    provider = query.get("provider", [None])[0]
                    refresh = query.get("refresh") == ["true"]
                    quota_requests.append({"provider": provider, "refresh": refresh})
                    if provider not in {"codex", "maso", "cursor", "antigravity"}:
                        report["unknown_requests"].append([request.method, request.url])
                        await route.fulfill(status=501, body="expected a single quota provider")
                        return
                    if provider == "antigravity":
                        if refresh:
                            antigravity_refreshes += 1
                        await asyncio.wait_for(quota_release.wait(), timeout=30)
                        if antigravity_refreshes == 1:
                            await route.fulfill(
                                status=503,
                                content_type="application/json",
                                body=json.dumps({"detail": "Temporary quota connection failure"}),
                            )
                            return
                    remaining = {
                        "codex": 75 if refresh else 85,
                        "maso": 60 if refresh else 80,
                        "cursor": 70 if refresh else 82,
                        "antigravity": 94 if refresh else 96,
                    }[provider]
                    labels = {
                        "codex": "5-hour limit",
                        # MASO labels a row with the model a person selects; an
                        # endpoint it does not list is named for what it is.
                        "maso": "Unlisted endpoint · b8c6q",
                        "cursor": "Spend limit · $820 / $1,000",
                        "antigravity": "Gemini Models · Weekly limit",
                    }
                    body = {
                        "providers": [
                            {
                                "provider": provider,
                                "available": True,
                                "state": "within",
                                "message": "",
                                "as_of": NOW,
                                "stale": False,
                                "limits": [
                                    {
                                        "scope": (
                                            "ep-test-b8c6q"
                                            if provider == "maso"
                                            else f"{provider}-window"
                                        ),
                                        "label": labels[provider],
                                        "state": "within",
                                        "used_percent": 100 - remaining,
                                        "remaining_percent": remaining,
                                        "resets_at": "2100-01-01T08:00:00Z",
                                    }
                                ],
                            }
                        ]
                    }
                    if (
                        provider == "maso"
                        and len([row for row in quota_requests if row["provider"] == "maso"]) == 1
                    ):
                        # Real quota failures use HTTP 200 with a provider-level
                        # unavailable state, optionally retaining successful limits.
                        body["providers"][0].update(
                            available=False,
                            state="unavailable",
                            stale=True,
                            message="MASO quota is unavailable. Showing the last successful reading.",
                        )
                elif request.method == "GET" and path == "/api/subagents":
                    # Every Chat polls Hub sub-agent links; this fixture has none.
                    body = []
                else:
                    report["unknown_requests"].append([request.method, path])
                    await route.fulfill(status=501, body="unknown fixture route")
                    return
                await route.fulfill(
                    status=200, content_type="application/json", body=json.dumps(body)
                )

            await context.route_web_socket("**/*", block_socket)
            await context.route("**/*", route_all)
            page = await context.new_page()
            await page.clock.install()
            page.on("pageerror", lambda error: report["page_errors"].append(str(error)))
            await page.goto(base + f"/?tab={TAB}", wait_until="domcontentloaded")
            await expect(page.get_by_text("Working before restart", exact=True)).to_be_visible()
            composer = page.locator(".composer-textarea:visible").first
            await composer.fill("Keep this unsent draft")

            extensions_trigger = page.get_by_label("Extensions", exact=True)
            await extensions_trigger.click()
            quota_started = asyncio.get_running_loop().time()
            await page.get_by_role("button", name="Provider quota", exact=True).click()
            quota_dialog = page.get_by_role("dialog", name="Provider quota", exact=True)
            await expect(quota_dialog).to_be_visible()
            codex_quota = quota_dialog.locator('[data-provider="codex"]')
            maso_quota = quota_dialog.locator('[data-provider="maso"]')
            antigravity_quota = quota_dialog.locator('[data-provider="antigravity"]')
            close_quota_btn = quota_dialog.get_by_role(
                "button", name="Close provider quota", exact=True
            )
            refresh_quota_btn = quota_dialog.get_by_role(
                "button", name="Refresh provider quota", exact=True
            )
            # Antigravity remains blocked until the browser has observed both
            # fast providers. The test cannot pass by waiting for all three.
            await expect(codex_quota).to_contain_text("85% left")
            report["quota_mock_visible_ms"] = {
                "codex": round((asyncio.get_running_loop().time() - quota_started) * 1000)
            }
            await expect(maso_quota).to_contain_text("80% left")
            # A quota row's tooltip keeps the identifier behind its label: the
            # panel labels MASO endpoints its catalog does not list as
            # "Unlisted endpoint · <code>", and the endpoint stays reachable.
            maso_label = maso_quota.locator(".quota-row-label").first
            await expect(maso_label).to_have_text("Unlisted endpoint · b8c6q")
            await expect(maso_label).to_have_attribute(
                "title", "Unlisted endpoint · b8c6q (ep-test-b8c6q)"
            )
            report["quota_mock_visible_ms"]["maso"] = round(
                (asyncio.get_running_loop().time() - quota_started) * 1000
            )
            await expect(antigravity_quota).to_contain_text("Loading quota...")
            await expect(antigravity_quota).to_have_attribute("aria-busy", "true")
            await expect(refresh_quota_btn).to_be_disabled()
            await expect(maso_quota).to_contain_text("MASO quota is unavailable")
            await maso_quota.get_by_role("button", name="Retry MASO quota", exact=True).click()
            await expect(maso_quota).to_contain_text("60% left")
            await expect(maso_quota.get_by_role("button", name="Retry MASO quota")).to_have_count(0)
            await expect(antigravity_quota).to_have_attribute("aria-busy", "true")
            await expect(refresh_quota_btn).to_be_disabled()
            assert quota_requests[-1] == {"provider": "maso", "refresh": True}
            assert len(quota_requests) == 5, "retry must not wait for or restart another provider"
            report["quota_200_unavailable_retry_while_pending"] = True
            # The retry button disappears after recovery. Keyboard navigation
            # must still reach the only enabled dialog action while loading.
            await page.keyboard.press("Tab")
            await expect(close_quota_btn).to_be_focused()
            assert not quota_release.is_set()
            assert await quota_dialog.locator(".quota-provider").evaluate_all(
                "nodes => nodes.map(node => node.dataset.provider)"
            ) == ["codex", "maso", "cursor", "antigravity"]
            await expect(close_quota_btn).to_be_in_viewport()
            await expect(refresh_quota_btn).to_be_in_viewport()
            await page.screenshot(path=str(output / "quota-progressive-1280.png"))
            report["screenshots"].append("quota-progressive-1280.png")
            quota_release.set()
            await expect(antigravity_quota).to_contain_text("96% left")
            report["quota_mock_visible_ms"]["antigravity_after_test_release"] = round(
                (asyncio.get_running_loop().time() - quota_started) * 1000
            )
            await expect(refresh_quota_btn).to_be_enabled()
            await expect(close_quota_btn).to_be_focused()
            await page.keyboard.press("Tab")
            await expect(refresh_quota_btn).to_be_focused()
            await page.keyboard.press("Shift+Tab")
            await expect(close_quota_btn).to_be_focused()

            quota_release.clear()
            await refresh_quota_btn.click()
            await expect(codex_quota).to_contain_text("75% left")
            await expect(maso_quota).to_contain_text("60% left")
            await expect(antigravity_quota).to_contain_text("96% left")
            await expect(antigravity_quota).to_contain_text("Refreshing quota...")
            quota_release.set()
            await expect(antigravity_quota).to_contain_text("Temporary quota connection failure")
            await expect(antigravity_quota).to_contain_text("Showing the previous reading")
            await expect(antigravity_quota).to_contain_text("96% left")
            await antigravity_quota.get_by_role(
                "button", name="Retry Antigravity quota", exact=True
            ).click()
            await expect(antigravity_quota).to_contain_text("94% left")
            await expect(antigravity_quota.get_by_role("alert")).to_have_count(0)
            assert quota_requests[-1] == {"provider": "antigravity", "refresh": True}
            assert [row["provider"] for row in quota_requests].count("codex") == 2
            assert [row["provider"] for row in quota_requests].count("maso") == 3
            assert [row["provider"] for row in quota_requests].count("cursor") == 2
            assert [row["provider"] for row in quota_requests].count("antigravity") == 3
            await close_quota_btn.click()
            await expect(quota_dialog).not_to_be_visible()
            await extensions_trigger.click()
            await page.get_by_role("button", name="Provider quota", exact=True).click()
            await expect(antigravity_quota).to_contain_text("94% left")
            assert len(quota_requests) == 10, "reopening must reuse the existing readings"
            await page.keyboard.press("Escape")
            await expect(quota_dialog).not_to_be_visible()
            await expect(extensions_trigger).to_be_focused()
            report["quota_progressive_refresh"] = True
            report["quota_failed_refresh_preserves_reading"] = True
            report["quota_retry_is_provider_scoped"] = True

            # The app replaces its toolbar at the mobile breakpoint. Open the
            # quota control in each layout, rather than expecting a dialog on an
            # unmounted desktop toolbar to survive the layout switch.
            for width in (720, 390, 1280):
                await page.set_viewport_size({"width": width, "height": 900})
                menu_label = "App menu" if width <= 768 else "Extensions"
                await page.get_by_label(menu_label, exact=True).click()
                await page.get_by_role("button", name="Provider quota", exact=True).click()
                await expect(refresh_quota_btn).to_be_enabled()
                await expect(antigravity_quota).to_contain_text("Gemini Models · Weekly limit")
                await expect(close_quota_btn).to_be_in_viewport()
                await expect(refresh_quota_btn).to_be_in_viewport()
                await page.screenshot(path=str(output / f"quota-layout-{width}.png"))
                report["screenshots"].append(f"quota-layout-{width}.png")
                await close_quota_btn.click()
                await expect(quota_dialog).not_to_be_visible()

            async def open_dialog():
                await page.get_by_label("Extensions", exact=True).click()
                await page.get_by_role("button", name="Build and restart", exact=True).click()
                dialog = page.get_by_role("dialog", name="Build and restart service", exact=True)
                await expect(dialog).to_be_visible()
                return dialog

            dialog = await open_dialog()
            checkbox = dialog.get_by_role(
                "checkbox", name=re.compile("Continue interrupted Chats automatically")
            )
            await expect(checkbox).to_be_checked()
            await expect(dialog).to_contain_text("Please continue.")
            await page.screenshot(path=str(output / "restart-desktop.png"), full_page=True)
            await page.set_viewport_size({"width": 390, "height": 844})
            await expect(checkbox).to_be_in_viewport()
            await expect(
                dialog.get_by_role("button", name="Build and restart", exact=True)
            ).to_be_in_viewport()
            await page.screenshot(path=str(output / "restart-mobile.png"), full_page=True)
            report["screenshots"].extend(["restart-desktop.png", "restart-mobile.png"])
            # This native <dialog> is a phone sheet. With the keyboard open the
            # shared overlay rule must lift it above the keyboard and keep its
            # header inside the viewport; a lift without a bound pushes the top
            # off-screen instead.
            keyboard = await dialog.evaluate("""el => {
                    const root = document.documentElement
                    root.style.setProperty('--visual-viewport-height', '480px')
                    root.style.setProperty('--keyboard-height', '364px')
                    const box = el.getBoundingClientRect()
                    return { top: box.top, bottom: box.bottom, height: box.height }
                }""")
            assert keyboard["top"] >= -1, keyboard
            assert keyboard["bottom"] <= 480 + 1, keyboard
            await dialog.evaluate("""() => {
                    const root = document.documentElement
                    root.style.removeProperty('--visual-viewport-height')
                    root.style.removeProperty('--keyboard-height')
                }""")
            await page.set_viewport_size({"width": 1280, "height": 900})
            await dialog.get_by_role("button", name="Build and restart", exact=True).click()
            for _ in range(30):
                await page.clock.fast_forward(5000)
                await asyncio.sleep(0.1)
                if failures >= 9:
                    break
            await expect(page.get_by_text("Recovered after restart", exact=True)).to_be_visible()
            await expect(page.get_by_role("heading", name="Service is back online")).to_be_visible()
            await expect(page.locator(".restart-dialog")).to_contain_text("1 started")
            await page.locator(".restart-dialog").get_by_role(
                "button", name="Close", exact=True
            ).click()
            await expect(composer).to_have_value("Keep this unsent draft")
            assert len(posts) == 1 and posts[0]["resume_running_chats"] is True

            # The explicit opt-out is a new request; it must not inherit the
            # previous checked choice or send a second continuation.
            dialog = await open_dialog()
            await dialog.get_by_role(
                "checkbox", name=re.compile("Continue interrupted Chats automatically")
            ).uncheck()
            await dialog.get_by_role("button", name="Build and restart", exact=True).click()
            for _ in range(6):
                await page.clock.fast_forward(1000)
                await asyncio.sleep(0.1)
            await expect(page.get_by_role("heading", name="Service is back online")).to_be_visible()
            assert len(posts) == 2 and posts[1]["resume_running_chats"] is False
            assert posts[0]["request_id"] != posts[1]["request_id"]
            assert not report["unknown_requests"], report["unknown_requests"]
            assert not report["page_errors"], report["page_errors"]
            assert not any(path.endswith(("/retry", "/send")) for _, path in report["api_requests"])
            report.update(
                result="PASS",
                outage_wait_attempts=failures,
                transient_failures=min(failures, 8),
                draft_preserved=True,
                lost_response_single_post=True,
                provider_replacements=0,
            )
        except BaseException as exc:
            quota_release.set()
            failure = exc
            report["error_type"] = type(exc).__name__
            if page is not None:
                try:
                    await page.screenshot(path=str(output / "failure.png"), full_page=True)
                except Exception:
                    pass
    (output / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    if failure is not None:
        raise failure


if __name__ == "__main__":
    run_browser_main(main)
