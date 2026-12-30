"""HTTP client for the Claude Hub workspace REST API."""

from __future__ import annotations

import ipaddress
import sys
from pathlib import Path
from types import TracebackType
from typing import Any, Dict, Optional, Type

import httpx

from claude_hub.models import redact_session_json_payload


class HubError(Exception):
    """Raised when a Claude Hub API request fails.

    ``status`` carries the HTTP status code when the failure originated from an
    error response (>= 400); it is ``None`` for transport-level errors.
    """

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _format_detail(detail: Any) -> str:
    """Render a FastAPI error ``detail`` into a readable string.

    FastAPI validation errors (HTTP 422) carry a *list* of error dicts in
    ``detail``; str()-ing that verbatim yields an ugly raw repr. For lists we
    extract each item's ``msg`` (prefixed with the offending field name from the
    last element of ``loc`` when available) and join with ``"; "``. Plain string
    details are returned unchanged.
    """
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        parts = []
        for item in detail:
            if isinstance(item, dict):
                msg = item.get("msg")
                loc = item.get("loc")
                field = None
                if isinstance(loc, (list, tuple)) and loc:
                    field = str(loc[-1])
                if msg is not None:
                    parts.append(f"{field}: {msg}" if field else str(msg))
                else:
                    parts.append(str(item))
            else:
                parts.append(str(item))
        return "; ".join(parts)
    return str(detail)


def _parse_cookie_string(cookie: str) -> Dict[str, str]:
    """Parse a ``"k=v; k2=v2"`` cookie header into a dict."""
    jar: Dict[str, str] = {}
    for part in cookie.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, _, value = part.partition("=")
        key = key.strip()
        if not key:
            # Skip malformed parts with an empty key (e.g. "=v").
            continue
        jar[key] = value.strip()
    return jar


def _ipv6_loopback_hint(url: httpx.URL) -> Optional[str]:
    """Return ``http://[::1]:<port>`` when ``url`` targets IPv4 loopback.

    A failure against an IPv4 loopback address on an IPv6-only host can be
    fixed by switching to the IPv6 loopback at the SAME port. For other hosts
    (including non-loopback names that resolve to IPv6 elsewhere) there is no
    equivalent address to derive, so ``None`` is returned.
    """
    try:
        host = ipaddress.ip_address(url.host)
    except ValueError:
        return None
    if isinstance(host, ipaddress.IPv4Address) and host.is_loopback:
        return f"http://[::1]:{url.port}"
    return None


def _sanitize_attempted_url(url: httpx.URL) -> httpx.URL:
    """Strip query and userinfo from ``url`` before showing it in an error.

    Transport failures render the attempted endpoint for diagnosis, but the
    query string can carry OAuth ``code``/``state`` values (e.g. the auth
    callback) and URL userinfo can carry a password. Scheme, host, port and
    path are retained because they identify the failing endpoint.
    """
    return url.copy_with(query=None, username="", password="")


class HubClient:
    """Thin typed wrapper around the Claude Hub workspace API.

    Authentication is performed via a session cookie. Pass ``token`` to set the
    ``cookie_name`` cookie directly, or ``cookie`` to supply a raw cookie header
    string (``"k=v; k2=v2"``) that may carry additional cookies.
    """

    def __init__(
        self,
        base_url: str,
        token: Optional[str] = None,
        cookie: Optional[str] = None,
        cookie_name: str = "claude_hub_session",
        timeout: float = 30.0,
        transport: Optional[httpx.BaseTransport] = None,
        verbose: bool = False,
    ) -> None:
        self._verbose = verbose
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            trust_env=False,
            transport=transport,
        )
        if token:
            self._client.cookies.set(cookie_name, token)
        elif cookie:
            for key, value in _parse_cookie_string(cookie).items():
                self._client.cookies.set(key, value)

    def __enter__(self) -> "HubClient":
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP connection pool."""
        self._client.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        data: Any = None,
        files: Any = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        resp = self.request_response(
            method,
            path,
            json=json,
            data=data,
            files=files,
            params=params,
            timeout=timeout,
            headers=headers,
        )

        if resp.status_code == 204 or not resp.content:
            return None
        content_type = resp.headers.get("content-type", "")
        if "json" not in content_type:
            return resp.text
        return resp.json()

    def request_response(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        data: Any = None,
        files: Any = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> httpx.Response:
        # Build the request up front so verbose logging reflects the REAL
        # outgoing URL (httpx's own base_url+path joining), and so the URL is
        # available to log even when sending raises.
        # httpx 0.28 Client.send has no timeout kwarg. Per-request timeout
        # belongs on build_request, which stores it in request.extensions.
        if headers and {name.lower() for name in headers} & {"authorization", "cookie"}:
            raise ValueError("request headers cannot override Hub authentication")
        build_kwargs: Dict[str, Any] = {
            "json": json,
            "data": data,
            "files": files,
            "params": params,
            "headers": headers,
        }
        if timeout is not None:
            build_kwargs["timeout"] = timeout
        request = self._client.build_request(method, path, **build_kwargs)
        if self._verbose:
            print(f"{request.method} {request.url}", file=sys.stderr)
        try:
            resp = self._client.send(request)
        except httpx.HTTPError as e:
            # Never render the raw URL here: the auth callback query carries
            # OAuth code/state and base URLs may embed userinfo passwords.
            sanitized_url = _sanitize_attempted_url(request.url)
            loopback_hint = _ipv6_loopback_hint(sanitized_url)
            if loopback_hint is not None:
                ipv6_suggestion = (
                    "on IPv6-only hosts try the IPv6 loopback at the same "
                    f"port ({loopback_hint})"
                )
            else:
                ipv6_suggestion = (
                    "on IPv6-only hosts try the IPv6 loopback address at the same port"
                )
            raise HubError(
                f"Could not connect to Claude Hub at {sanitized_url}: {e}. "
                "Check that the Hub is running and the address is reachable; "
                f"{ipv6_suggestion}, or set CLAUDE_HUB_URL."
            ) from e

        if resp.status_code >= 400:
            detail: str
            try:
                body = resp.json()
                if isinstance(body, dict) and "detail" in body:
                    detail = _format_detail(body["detail"])
                else:
                    detail = resp.text
            except ValueError:
                detail = resp.text
            raise HubError(detail or f"HTTP {resp.status_code}", resp.status_code)

        return resp

    def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        """Generic REST escape hatch for current and future API routes."""
        return self._request(method, path, json=json, params=params, timeout=timeout)

    # -- Auth / system ------------------------------------------------------

    def auth_login_response(self) -> httpx.Response:
        """GET /api/auth/login."""
        return self.request_response("GET", "/api/auth/login")

    def auth_callback_response(self, code: str, state: str = "") -> httpx.Response:
        """GET /api/auth/callback."""
        return self.request_response(
            "GET", "/api/auth/callback", params={"code": code, "state": state}
        )

    def get_current_user(self) -> Any:
        """GET /api/auth/me."""
        return self._request("GET", "/api/auth/me")

    def check_auth(self) -> Any:
        """GET /api/auth/check."""
        return self._request("GET", "/api/auth/check")

    def logout(self) -> Any:
        """POST /api/auth/logout."""
        return self._request("POST", "/api/auth/logout")

    def get_quota(self, refresh: bool = False, provider: Optional[str] = None) -> Any:
        """GET /api/quota."""
        # Allow the server's 30s Antigravity budget to return its own timeout
        # reading instead of losing all providers to the HTTP client's deadline.
        params: Dict[str, str] = {}
        if refresh:
            params["refresh"] = "true"
        if provider:
            params["provider"] = provider
        return self._request(
            "GET",
            "/api/quota",
            params=params or None,
            timeout=35.0,
        )

    # -- Workspaces ---------------------------------------------------------

    def list_workspaces(self) -> Any:
        """GET /api/workspaces."""
        return self._request("GET", "/api/workspaces")

    def ensure_workspace(self, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/ensure."""
        return self._request("POST", "/api/workspaces/ensure", json=body)

    def update_workspace(self, workspace_id: str, body: Dict[str, Any]) -> Any:
        """PATCH /api/workspaces/{workspace_id}."""
        return self._request("PATCH", f"/api/workspaces/{workspace_id}", json=body)

    def merge_workspaces(self, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/merge."""
        return self._request("POST", "/api/workspaces/merge", json=body)

    def delete_workspace(self, workspace_id: str) -> None:
        """DELETE /api/workspaces/{workspace_id}."""
        self._request("DELETE", f"/api/workspaces/{workspace_id}")

    def get_board_overview(self, *, done_per_workspace: int = 8) -> Any:
        """GET /api/workspaces/board-overview."""
        return self._request(
            "GET",
            "/api/workspaces/board-overview",
            params={"done_per_workspace": done_per_workspace},
        )

    def get_board(self, workspace_id: str, *, include_archived: bool = False) -> Any:
        """GET /api/workspaces/{workspace_id}/board."""
        params = {"include_archived": True} if include_archived else None
        return self._request("GET", f"/api/workspaces/{workspace_id}/board", params=params)

    def get_attachment_response(self, attachment_id: str) -> httpx.Response:
        """GET /api/workspaces/attachments/{attachment_id}."""
        return self.request_response("GET", f"/api/workspaces/attachments/{attachment_id}")

    # -- Tasks --------------------------------------------------------------

    def get_task(self, task_id: str) -> Any:
        """GET /api/workspaces/tasks/{task_id}."""
        return self._request("GET", f"/api/workspaces/tasks/{task_id}")

    def get_task_status(
        self,
        task_id: str,
        *,
        reports_limit: int = 0,
        include_brief: bool = False,
    ) -> Any:
        """GET /api/workspaces/tasks/{task_id}/status."""
        params: Dict[str, Any] = {
            "reports_limit": reports_limit,
            "include_brief": include_brief,
        }
        return self._request("GET", f"/api/workspaces/tasks/{task_id}/status", params=params)

    def create_task(self, workspace_id: str, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/{workspace_id}/tasks."""
        return self._request("POST", f"/api/workspaces/{workspace_id}/tasks", json=body)

    def start_task(self, task_id: str, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/tasks/{task_id}/start."""
        return self._request("POST", f"/api/workspaces/tasks/{task_id}/start", json=body)

    def continue_task(self, task_id: str, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/tasks/{task_id}/continue."""
        return self._request("POST", f"/api/workspaces/tasks/{task_id}/continue", json=body)

    def abort_task(self, task_id: str, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/tasks/{task_id}/abort."""
        return self._request("POST", f"/api/workspaces/tasks/{task_id}/abort", json=body)

    def request_task_review(self, task_id: str, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/tasks/{task_id}/request-review."""
        return self._request("POST", f"/api/workspaces/tasks/{task_id}/request-review", json=body)

    def update_task(self, task_id: str, body: Dict[str, Any]) -> Any:
        """PATCH /api/workspaces/tasks/{task_id}."""
        return self._request("PATCH", f"/api/workspaces/tasks/{task_id}", json=body)

    def delete_task(self, task_id: str) -> None:
        """DELETE /api/workspaces/tasks/{task_id}."""
        self._request("DELETE", f"/api/workspaces/tasks/{task_id}")

    def cleanup_task(self, task_id: str) -> Any:
        """POST /api/workspaces/tasks/{task_id}/cleanup."""
        return self._request("POST", f"/api/workspaces/tasks/{task_id}/cleanup")

    def sweep_acceptance(self, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/tasks/sweep-acceptance."""
        return self._request("POST", "/api/workspaces/tasks/sweep-acceptance", json=body)

    def reap_task_feedback(self, task_id: str, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/tasks/{task_id}/feedback/reap."""
        return self._request("POST", f"/api/workspaces/tasks/{task_id}/feedback/reap", json=body)

    def get_task_reports(self, workspace_id: str, task_id: str) -> Any:
        """GET /api/workspaces/{workspace_id}/tasks/{task_id}/reports."""
        return self._request("GET", f"/api/workspaces/{workspace_id}/tasks/{task_id}/reports")

    def get_task_brief(self, workspace_id: str, task_id: str) -> Any:
        """GET /api/workspaces/{workspace_id}/tasks/{task_id}/brief."""
        return self._request("GET", f"/api/workspaces/{workspace_id}/tasks/{task_id}/brief")

    def list_task_tree(self, workspace_id: str, task_id: Optional[str] = None) -> Any:
        """GET /api/workspaces/{workspace_id}/tasks/tree or .../tasks/{task_id}/tree."""
        if task_id:
            return self._request("GET", f"/api/workspaces/{workspace_id}/tasks/{task_id}/tree")
        return self._request("GET", f"/api/workspaces/{workspace_id}/tasks/tree")

    def get_task_events(
        self,
        workspace_id: str,
        task_id: str,
        since_sequence: int = 0,
        subtree: bool = False,
    ) -> Any:
        """GET Task mailbox events for ``task:<task_id>``."""
        params: Dict[str, Any] = {
            "since_sequence": since_sequence,
            "subtree": subtree,
        }
        return self._request(
            "GET",
            f"/api/workspaces/{workspace_id}/tasks/{task_id}/events",
            params=params,
        )

    def wait_task_events(
        self,
        workspace_id: str,
        task_id: str,
        since_sequence: int = 0,
        subtree: bool = False,
        timeout_seconds: float = 30.0,
    ) -> Any:
        """POST Task mailbox wait (directed long-poll)."""
        params: Dict[str, Any] = {
            "since_sequence": since_sequence,
            "subtree": subtree,
            "timeout_seconds": timeout_seconds,
        }
        return self._request(
            "POST",
            f"/api/workspaces/{workspace_id}/tasks/{task_id}/wait",
            params=params,
            timeout=timeout_seconds + 5.0,
        )

    def ack_task_events(
        self,
        workspace_id: str,
        task_id: str,
        sequence: int,
    ) -> Any:
        """POST Task mailbox ACK (advance consumer cursor)."""
        body = {"sequence": sequence}
        return self._request(
            "POST",
            f"/api/workspaces/{workspace_id}/tasks/{task_id}/ack",
            json=body,
        )

    def followup_task(self, workspace_id: str, task_id: str, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/{workspace_id}/tasks/{task_id}/followup."""
        return self._request(
            "POST",
            f"/api/workspaces/{workspace_id}/tasks/{task_id}/followup",
            json=body,
        )

    # -- Agents / sessions --------------------------------------------------

    def get_session(self, session_id: str) -> Any:
        """GET /api/workspaces/sessions/{session_id}."""
        data = self._request("GET", f"/api/workspaces/sessions/{session_id}")
        return redact_session_json_payload(data)

    def get_session_stream_events(
        self, session_id: str, params: Optional[Dict[str, Any]] = None
    ) -> Any:
        """GET /api/workspaces/sessions/{session_id}/stream/events."""
        return self._request(
            "GET", f"/api/workspaces/sessions/{session_id}/stream/events", params=params
        )

    def ensure_agent(self, workspace_id: str, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/{workspace_id}/agent."""
        data = self._request("POST", f"/api/workspaces/{workspace_id}/agent", json=body)
        return redact_session_json_payload(data)

    def archive_session(self, workspace_id: str, session_id: str) -> Any:
        """Archive an idle managed Chat session while retaining its history."""
        data = self._request(
            "POST", f"/api/workspaces/{workspace_id}/sessions/{session_id}/archive"
        )
        return redact_session_json_payload(data)

    def unarchive_session(self, workspace_id: str, session_id: str) -> Any:
        """Restore an archived managed Chat session."""
        data = self._request(
            "POST", f"/api/workspaces/{workspace_id}/sessions/{session_id}/unarchive"
        )
        return redact_session_json_payload(data)

    def delete_session(self, session_id: str) -> None:
        """DELETE /api/workspaces/sessions/{session_id}."""
        self._request("DELETE", f"/api/workspaces/sessions/{session_id}")

    def send_session(self, session_id: str, body: Dict[str, Any]) -> None:
        """POST /api/workspaces/sessions/{session_id}/send (204)."""
        self._request("POST", f"/api/workspaces/sessions/{session_id}/send", json=body)

    def get_terminal_history(self, tab_id: str, lines: int = 100) -> Any:
        """GET /api/terminal/history/{tab_id}?lines=N."""
        return self._request("GET", f"/api/terminal/history/{tab_id}", params={"lines": lines})

    def create_report(self, session_id: str, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/sessions/{session_id}/reports."""
        return self._request("POST", f"/api/workspaces/sessions/{session_id}/reports", json=body)

    # -- Tabs / remote ------------------------------------------------------

    def list_tabs(self, *, include_subagents: bool = True) -> Any:
        """GET /api/tabs."""
        params = None if include_subagents else {"include_subagents": "false"}
        return self._request("GET", "/api/tabs", params=params)

    def list_archived_tabs(self, *, include_subagents: bool = True) -> Any:
        """GET /api/tabs/archived."""
        params = None if include_subagents else {"include_subagents": "false"}
        return self._request("GET", "/api/tabs/archived", params=params)

    def list_tab_statuses(self, *, include_subagents: bool = True) -> Any:
        """GET /api/tabs/status."""
        params = None if include_subagents else {"include_subagents": "false"}
        return self._request("GET", "/api/tabs/status", params=params)

    def create_tab(self, body: Dict[str, Any]) -> Any:
        """POST /api/tabs."""
        return self._request("POST", "/api/tabs", json=body)

    def get_tab(self, tab_id: str) -> Any:
        """GET /api/tabs/{tab_id}."""
        return self._request("GET", f"/api/tabs/{tab_id}")

    def get_tab_stream_events(self, tab_id: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """GET /api/workspaces/tabs/{tab_id}/stream/events."""
        return self._request("GET", f"/api/workspaces/tabs/{tab_id}/stream/events", params=params)

    def get_tab_history(
        self,
        tab_id: str,
        *,
        turn: Optional[int] = None,
        search: Optional[str] = None,
    ) -> Any:
        """GET /api/tabs/{tab_id}/history with optional turn or keyword filter."""
        params: Dict[str, Any] = {}
        if turn is not None:
            params["turn"] = turn
        if search is not None and search.strip():
            params["search"] = search.strip()
        return self._request("GET", f"/api/tabs/{tab_id}/history", params=params or None)

    def update_tab(self, tab_id: str, body: Dict[str, Any]) -> Any:
        """PUT /api/tabs/{tab_id}."""
        return self._request("PUT", f"/api/tabs/{tab_id}", json=body)

    def archive_tab(self, tab_id: str) -> Any:
        """POST /api/tabs/{tab_id}/archive."""
        return self._request("POST", f"/api/tabs/{tab_id}/archive")

    def unarchive_tab(self, tab_id: str) -> Any:
        """POST /api/tabs/{tab_id}/unarchive."""
        return self._request("POST", f"/api/tabs/{tab_id}/unarchive")

    def delete_tab(self, tab_id: str) -> None:
        """DELETE /api/tabs/{tab_id}."""
        self._request("DELETE", f"/api/tabs/{tab_id}")

    def send_tab_message(self, tab_id: str, body: Dict[str, Any]) -> Any:
        """POST a durable ordinary Chat-tab turn; response is an inbox receipt."""
        return self._request("POST", f"/api/workspaces/tabs/{tab_id}/messages", json=body)

    def get_tab_message(self, tab_id: str, message_id: str) -> Any:
        """GET a Chat-tab inbox receipt/status."""
        return self._request("GET", f"/api/workspaces/tabs/{tab_id}/messages/{message_id}")

    def cancel_tab_message(self, tab_id: str, message_id: str) -> Any:
        """DELETE a queued/waiting inbox message (not an active provider turn)."""
        return self._request("DELETE", f"/api/workspaces/tabs/{tab_id}/messages/{message_id}")

    def list_remote_profiles(self) -> Any:
        """GET /api/remote/profiles."""
        return self._request("GET", "/api/remote/profiles")

    def list_remote_directory(self, profile_id: str, path: Optional[str] = None) -> Any:
        """GET /api/remote/filesystem/list."""
        params: Dict[str, Any] = {"profile_id": profile_id}
        if path is not None:
            params["path"] = path
        return self._request("GET", "/api/remote/filesystem/list", params=params)

    # -- Lessons ------------------------------------------------------------

    def list_lessons(self, workspace_id: str, params: Dict[str, Any]) -> Any:
        """GET /api/workspaces/{workspace_id}/lessons."""
        return self._request("GET", f"/api/workspaces/{workspace_id}/lessons", params=params)

    def get_lesson(self, workspace_id: str, lesson_id: str) -> Any:
        """GET /api/workspaces/{workspace_id}/lessons/{lesson_id}."""
        return self._request("GET", f"/api/workspaces/{workspace_id}/lessons/{lesson_id}")

    def delete_lesson(self, workspace_id: str, lesson_id: str) -> Any:
        """DELETE /api/workspaces/{workspace_id}/lessons/{lesson_id}.

        Returns the archived lesson JSON, or ``None`` when the server replies
        with 204 No Content.
        """
        return self._request("DELETE", f"/api/workspaces/{workspace_id}/lessons/{lesson_id}")

    def create_lesson(self, workspace_id: str, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/{workspace_id}/lessons."""
        return self._request("POST", f"/api/workspaces/{workspace_id}/lessons", json=body)

    def summarize_lessons(self, workspace_id: str, body: Dict[str, Any]) -> Any:
        """POST /api/workspaces/{workspace_id}/lessons/summarize."""
        return self._request(
            "POST",
            f"/api/workspaces/{workspace_id}/lessons/summarize",
            json=body,
        )

    # -- Scheduled tasks ----------------------------------------------------

    def list_scheduled_tasks(self) -> Any:
        """GET /api/scheduled-tasks."""
        return self._request("GET", "/api/scheduled-tasks")

    def create_scheduled_task(self, body: Dict[str, Any]) -> Any:
        """POST /api/scheduled-tasks."""
        return self._request("POST", "/api/scheduled-tasks", json=body)

    def get_scheduled_task(self, task_id: str) -> Any:
        """GET /api/scheduled-tasks/{task_id}."""
        return self._request("GET", f"/api/scheduled-tasks/{task_id}")

    def update_scheduled_task(self, task_id: str, body: Dict[str, Any]) -> Any:
        """PATCH /api/scheduled-tasks/{task_id}."""
        return self._request("PATCH", f"/api/scheduled-tasks/{task_id}", json=body)

    def delete_scheduled_task(self, task_id: str) -> None:
        """DELETE /api/scheduled-tasks/{task_id}."""
        self._request("DELETE", f"/api/scheduled-tasks/{task_id}")

    def run_scheduled_task(self, task_id: str) -> Any:
        """POST /api/scheduled-tasks/{task_id}/run."""
        return self._request("POST", f"/api/scheduled-tasks/{task_id}/run")

    def list_scheduled_task_runs(self, task_id: str) -> Any:
        """GET /api/scheduled-tasks/{task_id}/runs."""
        return self._request("GET", f"/api/scheduled-tasks/{task_id}/runs")

    def cancel_scheduled_task_run(self, run_id: str) -> Any:
        """POST /api/scheduled-tasks/runs/{run_id}/cancel."""
        return self._request("POST", f"/api/scheduled-tasks/runs/{run_id}/cancel")

    def clear_scheduled_task_backlog(self, task_id: str) -> Any:
        """POST /api/scheduled-tasks/{task_id}/runs/clear."""
        return self._request("POST", f"/api/scheduled-tasks/{task_id}/runs/clear")

    def get_task_capabilities(self, workspace_id: str) -> Any:
        """GET the record/dispatch capabilities for a workspace."""
        return self._request("GET", f"/api/workspaces/{workspace_id}/task-capabilities")

    def record_task_progress(
        self,
        workspace_id: str,
        task_id: str,
        body: Dict[str, Any],
        reporter_key: str,
    ) -> Any:
        """Record initiator-managed Task progress without dispatching it."""
        return self._request(
            "POST",
            f"/api/workspaces/{workspace_id}/tasks/{task_id}/progress",
            json=body,
            headers={"X-Task-Reporter-Key": reporter_key},
        )

    def handoff_task_execution(self, workspace_id: str, task_id: str, body: Dict[str, Any]) -> Any:
        """Transfer Task execution control without starting execution."""
        return self._request(
            "POST",
            f"/api/workspaces/{workspace_id}/tasks/{task_id}/handoff",
            json=body,
        )

    def register_task(self, workspace_id: str, body: Dict[str, Any]) -> Any:
        """Create or replay one initiator-controlled Task registration."""
        response = self.request_response("POST", f"/api/workspaces/{workspace_id}/tasks", json=body)
        data = response.json()
        return {
            "task": data,
            "replayed": response.headers.get("X-Task-Replayed", "false").lower() == "true",
        }

    def get_tab_task_context(self, tab_id: str) -> Any:
        return self._request("GET", f"/api/workspaces/tabs/{tab_id}/task-context")

    # -- Subagents (claude-hub agent run) ------------------------------------

    def create_subagent(self, body: Dict[str, Any]) -> Any:
        """POST /api/subagents: create a subagent Chat and start its first turn."""
        return self._request("POST", "/api/subagents", json=body)

    def send_subagent_turn(self, subagent_id: str, body: Dict[str, Any]) -> Any:
        """POST a follow-up turn to a kept subagent."""
        return self._request("POST", f"/api/subagents/{subagent_id}/turns", json=body)

    def get_subagent_turn(
        self, subagent_id: str, turn_id: Optional[str] = None, *, wait: float = 0.0
    ) -> Any:
        """Long-poll one turn result; the HTTP timeout covers the server wait."""
        path = f"/api/subagents/{subagent_id}/turns/{turn_id or 'latest'}"
        return self._request(
            "GET", path, params={"wait": wait} if wait else None, timeout=wait + 30.0
        )

    def list_subagents(self, params: Dict[str, Any]) -> Any:
        return self._request("GET", "/api/subagents", params=params)

    def cancel_subagent(self, subagent_id: str, turn_id: Optional[str] = None) -> Any:
        """Cancel the running turn, or only ``turn_id`` when given."""
        return self._request(
            "POST",
            f"/api/subagents/{subagent_id}/cancel",
            params={"turn_id": turn_id} if turn_id else None,
        )

    def notify_subagent_parent(self, subagent_id: str, turn_id: Optional[str] = None) -> Any:
        return self._request(
            "POST",
            f"/api/subagents/{subagent_id}/notify-parent",
            params={"turn_id": turn_id} if turn_id else None,
        )

    def close_subagent(self, subagent_id: str) -> Any:
        return self._request("POST", f"/api/subagents/{subagent_id}/close")

    def accept_subagent_task(self, subagent_id: str) -> Any:
        return self._request("POST", f"/api/subagents/{subagent_id}/accept-task")

    # -- Timing & Bottleneck Analytics (claude-hub timing) -------------------

    def get_timing_overview(self, params: Optional[Dict[str, Any]] = None) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        return self._request("GET", "/api/timing/overview", params=clean or None, timeout=60.0)

    def get_session_timing(
        self, session_or_tab_id: str, params: Optional[Dict[str, Any]] = None
    ) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        return self._request(
            "GET",
            f"/api/timing/sessions/{session_or_tab_id}",
            params=clean or None,
            timeout=60.0,
        )

    def get_task_timing(self, task_id: str, params: Optional[Dict[str, Any]] = None) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        return self._request(
            "GET", f"/api/timing/tasks/{task_id}", params=clean or None, timeout=60.0
        )

    def get_timing_insights(self, params: Optional[Dict[str, Any]] = None) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        return self._request("GET", "/api/timing/insights", params=clean or None, timeout=60.0)

    def get_timing_compare(self, params: Optional[Dict[str, Any]] = None) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        return self._request("GET", "/api/timing/compare", params=clean or None, timeout=90.0)

    # -- Global search (claude-hub search) -----------------------------------

    def search(
        self,
        query: str,
        *,
        scope: str = "all",
        workspace_id: Optional[str] = None,
        include_archived: bool = True,
        hot_hours: float = 48.0,
        limit: int = 15,
    ) -> Any:
        """GET /api/search."""
        params: Dict[str, Any] = {
            "q": query,
            "scope": scope,
            "include_archived": "true" if include_archived else "false",
            "hot_hours": hot_hours,
            "limit": limit,
        }
        if workspace_id:
            params["workspace_id"] = workspace_id
        return self._request("GET", "/api/search", params=params)
