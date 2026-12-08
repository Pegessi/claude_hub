"""MASO SSE stream consumer, settlement monitor, and reconnect reconciliation."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx


class _StreamClosedByServer(RuntimeError):
    """Non-reconnectable SSE termination or unrecoverable state gap."""


def _is_maintenance_node(node: Any) -> bool:
    return isinstance(node, dict) and bool(
        node.get("memory_maintenance") or node.get("artifact_maintenance")
    )


def _maintenance_child_ids(children: Any) -> set[str]:
    ids: set[str] = set()
    if not isinstance(children, list):
        return ids
    for child in children:
        if not isinstance(child, dict):
            continue
        if _is_maintenance_node(child):
            cid = child.get("agent_id")
            if isinstance(cid, str) and cid:
                ids.add(cid)
            for sub_id in _all_raw_child_ids(child.get("children")):
                ids.add(sub_id)
        else:
            ids |= _maintenance_child_ids(child.get("children"))
    return ids


def _all_raw_child_ids(children: Any) -> set[str]:
    ids: set[str] = set()
    if not isinstance(children, list):
        return ids
    for child in children:
        if not isinstance(child, dict):
            continue
        cid = child.get("agent_id")
        if isinstance(cid, str) and cid:
            ids.add(cid)
        ids |= _all_raw_child_ids(child.get("children"))
    return ids


def _plugin_statuses_active(
    plugin_statuses: Any, *, ignored_agent_ids: Optional[set[str]] = None
) -> bool:
    """True when MASO's ``indicator.plugin_statuses`` dict reports an active plugin status."""
    if not isinstance(plugin_statuses, dict):
        return False
    for aid, agent_bucket in plugin_statuses.items():
        if ignored_agent_ids and isinstance(aid, str) and aid in ignored_agent_ids:
            continue
        if not isinstance(agent_bucket, dict):
            continue
        for spec in agent_bucket.values():
            if not isinstance(spec, dict) or not spec:
                continue
            if spec.get("active") is not False:
                return True
    return False


def _tree_is_active(status: Dict[str, Any], *, _ignored_ids: Optional[set[str]] = None) -> bool:
    if _is_maintenance_node(status):
        return False
    ignored = (
        _ignored_ids if _ignored_ids is not None else _maintenance_child_ids(status.get("children"))
    )
    indicator = status.get("indicator") or {}
    running_list = [
        aid
        for aid in (indicator.get("running") or [])
        if isinstance(aid, str) and aid not in ignored
    ]
    condensing_raw = indicator.get("condensing")
    if isinstance(condensing_raw, dict):
        condensing_active = any(bool(v) for k, v in condensing_raw.items() if k not in ignored)
    elif isinstance(condensing_raw, list):
        condensing_active = any(isinstance(k, str) and k not in ignored for k in condensing_raw)
    else:
        condensing_active = bool(condensing_raw)
    if (
        status.get("is_running") is True
        or status.get("status") in {"running", "waiting", "paused", "aborting"}
        or running_list
        or condensing_active
        or _plugin_statuses_active(indicator.get("plugin_statuses"), ignored_agent_ids=ignored)
    ):
        return True
    return any(
        isinstance(child, dict)
        and not _is_maintenance_node(child)
        and _tree_is_active(child, _ignored_ids=ignored)
        for child in status.get("children", [])
    )


def _active_tree_agent_ids(
    status: Dict[str, Any], *, _ignored_ids: Optional[set[str]] = None
) -> set[str]:
    if _is_maintenance_node(status):
        return set()
    ignored = (
        _ignored_ids if _ignored_ids is not None else _maintenance_child_ids(status.get("children"))
    )
    active: set[str] = set()
    agent_id = status.get("agent_id")
    if isinstance(agent_id, str) and agent_id and agent_id not in ignored:
        node_status = status.get("status")
        # Real MASO sets top-level ``is_running=True`` whenever any agent in the
        # session tree is running, even when the root agent's own ``status`` is
        # ``"idle"``. Only treat ``is_running=True`` as node-level activity when
        # ``status`` is not explicitly ``"idle"``.
        node_running = node_status in {"running", "waiting", "paused", "aborting"} or (
            status.get("is_running") is True and node_status != "idle"
        )
        if node_running or _plugin_statuses_active(
            status.get("plugin_statuses"), ignored_agent_ids=ignored
        ):
            active.add(agent_id)
    indicator = status.get("indicator")
    if isinstance(indicator, dict):
        for running_id in indicator.get("running") or []:
            if isinstance(running_id, str) and running_id and running_id not in ignored:
                active.add(running_id)
        condensing = indicator.get("condensing")
        if isinstance(condensing, dict):
            for cid, val in condensing.items():
                if isinstance(cid, str) and cid and val and cid not in ignored:
                    active.add(cid)
        elif isinstance(condensing, list):
            for cid in condensing:
                if isinstance(cid, str) and cid and cid not in ignored:
                    active.add(cid)
        plugin_statuses = indicator.get("plugin_statuses")
        if isinstance(plugin_statuses, dict):
            for pid, bucket in plugin_statuses.items():
                if (
                    isinstance(pid, str)
                    and pid
                    and pid not in ignored
                    and _plugin_statuses_active({pid: bucket})
                ):
                    active.add(pid)
    for child in status.get("children") or []:
        if isinstance(child, dict) and not _is_maintenance_node(child):
            active |= _active_tree_agent_ids(child, _ignored_ids=ignored)
    return active


def _all_child_nodes(children: Any) -> Dict[str, Dict[str, Any]]:
    nodes: Dict[str, Dict[str, Any]] = {}
    if not isinstance(children, list):
        return nodes
    for child in children:
        if not isinstance(child, dict) or _is_maintenance_node(child):
            continue
        cid = child.get("agent_id")
        if isinstance(cid, str) and cid:
            nodes[cid] = child
        nodes.update(_all_child_nodes(child.get("children")))
    return nodes


def _status_has_known_activity_metadata(status: Dict[str, Any]) -> bool:
    if _all_child_nodes(status.get("children")):
        return True
    ignored = _maintenance_child_ids(status.get("children"))
    indicator = status.get("indicator")
    if not isinstance(indicator, dict):
        return False
    running = [
        aid
        for aid in (indicator.get("running") or [])
        if isinstance(aid, str) and aid not in ignored
    ]
    condensing = indicator.get("condensing")
    if isinstance(condensing, dict):
        cond_active = any(bool(v) for k, v in condensing.items() if k not in ignored)
    elif isinstance(condensing, list):
        cond_active = any(isinstance(k, str) and k not in ignored for k in condensing)
    else:
        cond_active = bool(condensing)
    return bool(
        running
        or cond_active
        or _plugin_statuses_active(indicator.get("plugin_statuses"), ignored_agent_ids=ignored)
    )


class MasoStreamMixin:
    """SSE stream reader, settlement monitor, and reconnect catch-up for MasoHttpSession."""

    _active_liveness_poll_s: float = 30.0
    _settlement_active_poll_s: float = 2.0
    _status_retry_delays: Tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 8.0)
    _stream_reconnect_delays: Tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 8.0)

    _root_agent_id: Optional[str]
    _accept_events: bool
    _reconnecting_stream: bool
    _submission_in_progress: bool
    _awaiting_message_id: Optional[str]
    _tree_end: Optional[Dict[str, Any]]
    _tree_open: bool
    _root_started: bool
    _last_stream_activity_at: float
    _stdout_generation: int
    _activity_serial: int
    _active_agents: set[str]
    _maintenance_agents: set[str]
    _pending_message_ids: List[str]
    _pending_confirmations: Dict[str, str]
    _last_sse_event_id: Optional[int]
    _baseline_sse_signatures: set[Tuple[Optional[int], str, str]]
    _seen_block_ids: set[str]
    _seen_tool_uses: set[str]
    _seen_tool_results: set[str]
    _agent_last_content: Dict[str, str]
    _agent_seen_contents: Dict[str, set[str]]
    _last_known_status: Optional[Dict[str, Any]]
    _stream_ready: Optional[asyncio.Future[None]]
    _stream_failed_generation: Optional[int]
    _last_error: Optional[str]
    _post_acknowledged: bool
    _message_id: Optional[str]
    _root_completed_before_disconnect: bool

    _http: Callable[[], httpx.AsyncClient]
    _path: Callable[[str], str]
    _request: Callable[..., Any]
    _queue_event: Callable[[int, str, Dict[str, Any]], None]
    _has_active_subagents: Callable[[], bool]
    _save_delivery: Callable[..., None]

    turn_in_flight: bool

    def _status_can_reconcile_delivery(self, status: Any) -> bool:
        if (
            isinstance(status, dict)
            and isinstance(status.get("agent_id"), str)
            and status.get("is_running") is False
            and status.get("status") == "idle"
            and not _tree_is_active(status)
        ):
            return True
        if not self._root_completed_before_disconnect or not isinstance(status, dict):
            return False
        if status.get("status") == "ended" or status.get("active") is False:
            return False
        root_id = status.get("agent_id")
        if not isinstance(root_id, str) or not root_id:
            return False
        raw_ind = status.get("indicator")
        indicator: Dict[str, Any] = raw_ind if isinstance(raw_ind, dict) else {}
        raw_running = indicator.get("running")
        running_ids: List[Any] = raw_running if isinstance(raw_running, list) else []
        condensing = indicator.get("condensing")
        if isinstance(condensing, dict):
            root_condensing = bool(condensing.get(root_id))
        elif isinstance(condensing, list):
            root_condensing = root_id in condensing
        else:
            root_condensing = False
        plugin_statuses = indicator.get("plugin_statuses")
        root_plugin_active = (
            _plugin_statuses_active({root_id: plugin_statuses.get(root_id)})
            if isinstance(plugin_statuses, dict)
            else False
        )
        # In real MASO Cowork, top-level ``is_running`` is session-tree-scoped
        # (True while any non-maintenance child is running even when root is
        # idle). Check root-scoped fields instead of ``is_running``.
        if (
            status.get("status") != "idle"
            or root_id in running_ids
            or root_condensing
            or root_plugin_active
        ):
            return False
        return _tree_is_active(status)

    async def _request_status_with_retry(self, generation: int) -> Dict[str, Any]:
        delays = self._status_retry_delays
        attempt = 0
        while True:
            try:
                status = await self._request(
                    "GET",
                    self._path("status"),
                    params={"auto_resume": "false"},
                )
            except RuntimeError as exc:
                if "returned HTTP 404" in str(exc):
                    raise
                if (
                    attempt >= len(delays)
                    or not self._accept_events
                    or generation != self._stdout_generation
                ):
                    raise
                delay = delays[attempt]
                attempt += 1
                await asyncio.sleep(delay)
                continue
            if not isinstance(status, dict):
                raise RuntimeError("MASO returned invalid settlement status")
            if status.get("status") == "ended" or status.get("active") is False:
                raise _StreamClosedByServer("MASO session ended")
            if status.get("agent_id") != self._root_agent_id:
                raise RuntimeError("MASO returned invalid settlement status")
            self._last_known_status = status
            maint_ids = _maintenance_child_ids(status.get("children"))
            if maint_ids:
                self._maintenance_agents |= maint_ids
                self._active_agents -= maint_ids
            return status

    def _can_reconnect_with_status(self, status: Dict[str, Any]) -> bool:
        if status.get("status") == "ended" or status.get("active") is False:
            return False
        ignored_maintenance = self._maintenance_agents | _maintenance_child_ids(
            status.get("children")
        )
        tracked_subagents = {
            aid
            for aid in self._active_agents
            if aid != self._root_agent_id and aid not in ignored_maintenance
        }
        if self._tree_end is not None or tracked_subagents or self._has_active_subagents():
            known_children = _all_child_nodes(status.get("children"))
            known_ids = set(known_children.keys()) | _active_tree_agent_ids(
                status, _ignored_ids=ignored_maintenance
            )
            if tracked_subagents and not tracked_subagents.issubset(known_ids):
                return False
            if _tree_is_active(status, _ignored_ids=ignored_maintenance):
                return True
            if tracked_subagents and tracked_subagents.issubset(known_children.keys()):
                return True
            if not tracked_subagents and status.get("status") == "idle":
                return True
            return False
        if _status_has_known_activity_metadata(status):
            return True
        if (
            self._last_sse_event_id is not None
            and self._last_sse_event_id > 0
            and status.get("status") == "idle"
            and not _tree_is_active(status, _ignored_ids=ignored_maintenance)
        ):
            return True
        return False

    def _reconcile_reconnect_state(
        self,
        generation: int,
        indicator_data: Dict[str, Any],
        status_snapshot: Optional[Dict[str, Any]],
        indicator_active: set[str],
        *,
        replayed_ended: Optional[set[str]] = None,
    ) -> None:
        ignored_maintenance = self._maintenance_agents | _maintenance_child_ids(
            status_snapshot.get("children") if isinstance(status_snapshot, dict) else None
        )
        if ignored_maintenance:
            self._maintenance_agents |= ignored_maintenance
            self._active_agents -= ignored_maintenance
        ended_on_replay = replayed_ended or set()
        remote_active = {
            aid
            for aid in indicator_active
            if aid not in ignored_maintenance and aid not in ended_on_replay
        }
        missing_end = self._active_agents - remote_active
        if missing_end:
            raise _StreamClosedByServer(
                "MASO stream missed agent_end for previously active agent across reconnect"
            )
        if self._tree_end is None and not remote_active:
            raise _StreamClosedByServer(
                "MASO stream reconnected to idle session without root agent_end"
            )
        for aid in sorted(remote_active - self._active_agents):
            self._active_agents.add(aid)
            self._activity_serial += 1
            if aid == self._root_agent_id:
                self._tree_end = None
            if not self._tree_open:
                self._tree_open = True
                self._queue_event(generation, "hub_tree_started", {})
            self._queue_event(generation, "agent_start", {"agent_id": aid})
        if isinstance(status_snapshot, dict) and isinstance(
            status_snapshot.get("pending_confirmations"), list
        ):
            for conf in status_snapshot["pending_confirmations"]:
                if not isinstance(conf, dict):
                    continue
                call_id = conf.get("tool_call_id")
                conf_aid = conf.get("agent_id") or self._root_agent_id
                if (
                    isinstance(call_id, str)
                    and call_id
                    and isinstance(conf_aid, str)
                    and conf_aid
                    and conf_aid not in ignored_maintenance
                    and call_id not in self._pending_confirmations
                ):
                    self._pending_confirmations[call_id] = conf_aid
                    self._activity_serial += 1
                    self._queue_event(generation, "confirmation_required", conf)
        self._active_agents = remote_active
        self._root_started = self._root_started or bool(self._active_agents)
        if self._active_agents:
            self._queue_event(generation, "hub_tree_waiting", {})

    def _process_stream_event(
        self,
        generation: int,
        kind: str,
        data: Dict[str, Any],
        *,
        event_id: Optional[int] = None,
    ) -> None:
        if event_id is not None and event_id > 0:
            if self._last_sse_event_id is None or event_id > self._last_sse_event_id:
                self._last_sse_event_id = event_id
        agent_id = data.get("agent_id")
        if isinstance(agent_id, str) and agent_id:
            if _is_maintenance_node(data) or agent_id in self._maintenance_agents:
                self._maintenance_agents.add(agent_id)
                self._active_agents.discard(agent_id)
                return
        root = agent_id == self._root_agent_id
        if root and kind == "message_injected":
            injected_ids = {
                item.get("id")
                for item in data.get("injected", [])
                if isinstance(item, dict) and isinstance(item.get("id"), str)
            }
            if injected_ids:
                self._pending_message_ids = [
                    mid for mid in self._pending_message_ids if mid not in injected_ids
                ]
            if self._awaiting_message_id is not None and self._awaiting_message_id in injected_ids:
                self._awaiting_message_id = None
                self._tree_end = None
                self._root_started = True
                if isinstance(self._root_agent_id, str):
                    self._active_agents.add(self._root_agent_id)
        if root and kind in {
            "agent_start",
            "turn_start",
            "agent_error",
            "status_record",
            "context_condensing",
        }:
            self._root_started = True
        if not self._root_started:
            return
        if kind == "turn_start" and isinstance(agent_id, str):
            self._agent_last_content.pop(agent_id, None)
        elif kind in {"post_llm_response", "turn_end"} and isinstance(agent_id, str):
            block_id = data.get("id") or data.get("message_id")
            content = data.get("content")
            reasoning = data.get("reasoning_content")
            has_usage = bool(data.get("usage"))
            if isinstance(block_id, str) and block_id:
                if kind == "post_llm_response" and block_id in self._seen_block_ids:
                    return
                if content or reasoning or has_usage:
                    self._seen_block_ids.add(block_id)
            if isinstance(content, str) and content:
                prev = self._agent_last_content.get(agent_id)
                if (
                    prev
                    and not content.startswith(prev)
                    and content in self._agent_seen_contents.get(agent_id, set())
                ):
                    return
                if prev and not content.startswith(prev):
                    self._queue_event(
                        generation,
                        "turn_start",
                        {"agent_id": agent_id, "turn": data.get("turn", 0)},
                    )
                self._agent_last_content[agent_id] = content
                self._agent_seen_contents.setdefault(agent_id, set()).add(content)
        elif kind == "tool_use":
            tc_id = data.get("tool_call_id")
            if isinstance(tc_id, str) and tc_id:
                if tc_id in self._seen_tool_uses:
                    return
                self._seen_tool_uses.add(tc_id)
        elif kind == "tool_result":
            tc_id = data.get("tool_call_id")
            if isinstance(tc_id, str) and tc_id:
                if tc_id in self._seen_tool_results:
                    return
                self._seen_tool_results.add(tc_id)

        self._activity_serial += 1
        if kind == "agent_start" and isinstance(agent_id, str):
            self._active_agents.add(agent_id)
            if not self._tree_open:
                self._tree_open = True
                self._queue_event(generation, "hub_tree_started", {})
            if root:
                self._tree_end = None
        elif kind == "turn_start" and isinstance(agent_id, str):
            self._active_agents.add(agent_id)
            if root:
                self._tree_end = None
        elif kind == "agent_end" and isinstance(agent_id, str):
            self._active_agents.discard(agent_id)
            if self._awaiting_message_id is None and (
                root or (self._tree_end is None and self._root_agent_id not in self._active_agents)
            ):
                self._tree_end = {
                    **data,
                    "agent_id": self._root_agent_id,
                }
        call_id = data.get("tool_call_id")
        if isinstance(call_id, str) and isinstance(agent_id, str):
            if kind == "confirmation_required":
                self._pending_confirmations[call_id] = agent_id
            elif kind == "confirmation_resolved":
                self._pending_confirmations.pop(call_id, None)
        self._queue_event(generation, kind, data)

    async def _watch_settlement(self, generation: int) -> None:
        quiet_serial: Optional[int] = None
        while True:
            poll_s = (
                self._settlement_active_poll_s
                if (self._tree_end is not None and self._active_agents)
                else 0.25
            )
            await asyncio.sleep(poll_s)
            if (
                not self._accept_events
                or self._reconnecting_stream
                or self._submission_in_progress
                or self._awaiting_message_id is not None
            ):
                quiet_serial = None
                continue
            now = asyncio.get_running_loop().time()
            if self._tree_end is None:
                quiet_serial = None
                if (
                    not self.turn_in_flight
                    or (now - self._last_stream_activity_at) < self._active_liveness_poll_s
                ):
                    continue
                self._last_stream_activity_at = now
                status = await self._request_status_with_retry(generation)
                if (
                    generation != self._stdout_generation
                    or not self._accept_events
                    or self._reconnecting_stream
                    or self._submission_in_progress
                    or self._awaiting_message_id is not None
                ):
                    continue
                if _tree_is_active(status):
                    self._queue_event(generation, "hub_tree_waiting", {})
                continue
            serial = self._activity_serial
            status = await self._request_status_with_retry(generation)
            if generation != self._stdout_generation:
                return
            if (
                self._tree_end is None
                or self._reconnecting_stream
                or serial != self._activity_serial
                or self._submission_in_progress
                or self._awaiting_message_id is not None
            ):
                quiet_serial = None
                continue
            if self._active_agents or _tree_is_active(status):
                quiet_serial = None
                self._queue_event(generation, "hub_tree_waiting", {})
                continue
            if quiet_serial != serial:
                quiet_serial = serial
                continue
            ended, self._tree_end = self._tree_end, None
            self._tree_open = False
            self._queue_event(generation, "hub_tree_settled", ended)

    async def _consume_stream(self, generation: int) -> None:
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self._read_stream(generation))
                tasks.create_task(self._watch_settlement(generation))
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._stream_disconnected(generation)

    async def _read_stream_once(
        self,
        generation: int,
        *,
        is_reconnect: bool = False,
        status_snapshot: Optional[Dict[str, Any]] = None,
    ) -> bool:
        kind = ""
        event_id: Optional[int] = None
        data_lines: List[str] = []
        baseline = False
        saw_live_event = False
        replayed_ended: set[str] = set()
        if isinstance(status_snapshot, dict):
            maint_ids = _maintenance_child_ids(status_snapshot.get("children"))
            if maint_ids:
                self._maintenance_agents |= maint_ids
                self._active_agents -= maint_ids
        prev_last_id = self._last_sse_event_id or 0
        expected_next_id: Optional[int] = (
            prev_last_id + 1 if (is_reconnect and prev_last_id > 0) else None
        )
        headers: Optional[Dict[str, str]] = None
        if is_reconnect and self._last_sse_event_id is not None and self._last_sse_event_id > 0:
            headers = {"Last-Event-Id": str(self._last_sse_event_id)}
        async with self._http().stream(
            "GET", self._path("stream"), headers=headers, timeout=None
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if line.startswith("id:"):
                    raw_id = line[3:].strip()
                    try:
                        event_id = int(raw_id)
                    except ValueError:
                        event_id = None
                elif line.startswith("event:"):
                    kind = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip(" "))
                elif line == "":
                    cur_id, cur_kind, cur_lines = event_id, kind, data_lines
                    event_id, kind, data_lines = None, "", []
                    if not cur_lines:
                        continue
                    data = json.loads("\n".join(cur_lines))
                    if not isinstance(data, dict):
                        continue
                    self._last_stream_activity_at = asyncio.get_running_loop().time()
                    if cur_kind == "close":
                        raise _StreamClosedByServer("MASO session event stream closed by server")
                    if not baseline:
                        if not is_reconnect:
                            if cur_id is not None and cur_id > 0:
                                self._baseline_sse_signatures.add(
                                    (cur_id, cur_kind, json.dumps(data, sort_keys=True))
                                )
                                if (
                                    self._last_sse_event_id is None
                                    or cur_id > self._last_sse_event_id
                                ):
                                    self._last_sse_event_id = cur_id
                        else:
                            if cur_kind == "in_flight_snapshot":
                                if self._accept_events and self._root_started:
                                    for stream_entry in data.get("streams") or []:
                                        stream_aid = (
                                            stream_entry.get("agent_id")
                                            if isinstance(stream_entry, dict)
                                            else None
                                        )
                                        if (
                                            isinstance(stream_entry, dict)
                                            and isinstance(stream_aid, str)
                                            and stream_aid
                                            and stream_aid not in self._maintenance_agents
                                            and not _is_maintenance_node(stream_entry)
                                        ):
                                            saw_live_event = True
                                            self._queue_event(
                                                generation,
                                                "llm_token",
                                                {
                                                    "agent_id": stream_aid,
                                                    "content": stream_entry.get("content") or "",
                                                    "content_offset": 0,
                                                    "reasoning": stream_entry.get("reasoning")
                                                    or "",
                                                    "reasoning_offset": 0,
                                                },
                                            )
                                continue
                            if cur_kind != "indicator_snapshot":
                                sig = (cur_id, cur_kind, json.dumps(data, sort_keys=True))
                                if (
                                    self._accept_events
                                    and sig not in self._baseline_sse_signatures
                                    and cur_id is not None
                                    and cur_id > prev_last_id
                                ):
                                    if expected_next_id is not None and cur_id > expected_next_id:
                                        raise _StreamClosedByServer(
                                            "MASO stream replay sequence gap detected"
                                        )
                                    expected_next_id = cur_id + 1
                                    replayed_aid = data.get("agent_id")
                                    if isinstance(replayed_aid, str) and replayed_aid:
                                        if cur_kind == "agent_end":
                                            replayed_ended.add(replayed_aid)
                                        elif cur_kind in {"agent_start", "turn_start"}:
                                            replayed_ended.discard(replayed_aid)
                                    saw_live_event = True
                                    self._process_stream_event(
                                        generation, cur_kind, data, event_id=cur_id
                                    )
                                continue
                    if cur_kind == "indicator_snapshot":
                        baseline = True
                        ignored_maint = self._maintenance_agents | _maintenance_child_ids(
                            status_snapshot.get("children")
                            if isinstance(status_snapshot, dict)
                            else None
                        )
                        if ignored_maint:
                            self._maintenance_agents |= ignored_maint
                            self._active_agents -= ignored_maint
                        active = {
                            aid
                            for aid in (data.get("running") or [])
                            if isinstance(aid, str) and aid not in self._maintenance_agents
                        }
                        plugin_statuses = data.get("plugin_statuses")
                        if isinstance(plugin_statuses, dict):
                            for aid, bucket in plugin_statuses.items():
                                if (
                                    isinstance(aid, str)
                                    and aid not in self._maintenance_agents
                                    and isinstance(bucket, dict)
                                    and any(
                                        isinstance(spec, dict)
                                        and bool(spec)
                                        and spec.get("active") is not False
                                        for spec in bucket.values()
                                    )
                                ):
                                    active.add(aid)
                        condensing = data.get("condensing")
                        if isinstance(condensing, dict):
                            for aid, val in condensing.items():
                                if (
                                    isinstance(aid, str)
                                    and aid
                                    and val
                                    and aid not in self._maintenance_agents
                                ):
                                    active.add(aid)
                        elif isinstance(condensing, list):
                            for aid in condensing:
                                if (
                                    isinstance(aid, str)
                                    and aid
                                    and aid not in self._maintenance_agents
                                ):
                                    active.add(aid)
                        if is_reconnect:
                            self._reconcile_reconnect_state(
                                generation,
                                data,
                                status_snapshot,
                                active,
                                replayed_ended=replayed_ended,
                            )
                            self._reconnecting_stream = False
                        else:
                            self._active_agents = active
                            self._root_started = bool(self._active_agents)
                        if self._stream_ready is not None and not self._stream_ready.done():
                            self._stream_ready.set_result(None)
                    elif cur_kind == "in_flight_snapshot":
                        if is_reconnect and self._accept_events and self._root_started:
                            for stream_entry in data.get("streams") or []:
                                stream_aid = (
                                    stream_entry.get("agent_id")
                                    if isinstance(stream_entry, dict)
                                    else None
                                )
                                if (
                                    isinstance(stream_entry, dict)
                                    and isinstance(stream_aid, str)
                                    and stream_aid
                                    and stream_aid not in self._maintenance_agents
                                    and not _is_maintenance_node(stream_entry)
                                ):
                                    saw_live_event = True
                                    self._queue_event(
                                        generation,
                                        "llm_token",
                                        {
                                            "agent_id": stream_aid,
                                            "content": stream_entry.get("content") or "",
                                            "content_offset": 0,
                                            "reasoning": stream_entry.get("reasoning") or "",
                                            "reasoning_offset": 0,
                                        },
                                    )
                    elif baseline and self._accept_events and cur_kind == "status_records_snapshot":
                        records = data.get("status_records")
                        if isinstance(records, list):
                            for rec in records:
                                if not isinstance(rec, dict) or not (
                                    rec.get("active") is True or rec.get("state") == "retrying"
                                ):
                                    continue
                                rec_aid = rec.get("agent_id")
                                if isinstance(rec_aid, str) and rec_aid in self._maintenance_agents:
                                    continue
                                if rec_aid == self._root_agent_id:
                                    self._root_started = True
                                if self._root_started:
                                    self._activity_serial += 1
                                    self._queue_event(generation, "status_record", rec)
                    elif baseline and self._accept_events:
                        saw_live_event = True
                        self._process_stream_event(generation, cur_kind, data, event_id=cur_id)
        return saw_live_event

    async def _read_stream(self, generation: int) -> None:
        is_reconnect = False
        reconnect_attempt = 0
        status_snapshot: Optional[Dict[str, Any]] = None
        while True:
            try:
                saw_live = await self._read_stream_once(
                    generation,
                    is_reconnect=is_reconnect,
                    status_snapshot=status_snapshot,
                )
                if is_reconnect and saw_live:
                    reconnect_attempt = 0
                stream_exc: Exception = RuntimeError("MASO session event stream closed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                stream_exc = exc

            if not self._accept_events or generation != self._stdout_generation:
                return
            if isinstance(stream_exc, _StreamClosedByServer):
                raise stream_exc
            if (
                self._stream_ready is None
                or not self._stream_ready.done()
                or self._submission_in_progress
                or not self._post_acknowledged
                or self._awaiting_message_id is not None
            ):
                raise stream_exc
            if (
                isinstance(stream_exc, httpx.HTTPStatusError)
                and stream_exc.response.status_code == 404
            ):
                raise stream_exc

            delays = self._stream_reconnect_delays
            if reconnect_attempt >= len(delays):
                raise stream_exc
            delay = delays[reconnect_attempt]
            reconnect_attempt += 1
            self._reconnecting_stream = True
            await asyncio.sleep(delay)
            if not self._accept_events or generation != self._stdout_generation:
                return
            try:
                status_snapshot = await self._request_status_with_retry(generation)
            except Exception:
                raise stream_exc from None
            if not self._can_reconnect_with_status(status_snapshot):
                raise stream_exc
            is_reconnect = True

    async def _stream_disconnected(self, generation: int) -> None:
        self._reconnecting_stream = False
        self._stream_failed_generation = generation
        message = "MASO event stream disconnected; remote execution was not stopped. Inspect the MASO session before retrying."
        self._last_error = message
        if self._stream_ready is not None and not self._stream_ready.done():
            self._stream_ready.set_exception(RuntimeError("MASO event stream could not be opened"))
        elif self._accept_events and generation == self._stdout_generation:
            self._root_completed_before_disconnect = bool(
                self._post_acknowledged
                and self._awaiting_message_id is None
                and self._tree_end is not None
            )
            if self._message_id:
                self._save_delivery(
                    self._message_id,
                    uncertain=True,
                    post_acknowledged=self._post_acknowledged,
                )
            self._queue_event(generation, "hub_transport_error", {"error": message})
