"""MASO SSE stream consumer, settlement monitor, and reconnect reconciliation."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx


def _plugin_statuses_active(plugin_statuses: Any) -> bool:
    """True when MASO's ``indicator.plugin_statuses`` dict reports an active plugin status."""
    if not isinstance(plugin_statuses, dict):
        return False
    for agent_bucket in plugin_statuses.values():
        if not isinstance(agent_bucket, dict):
            continue
        for spec in agent_bucket.values():
            if not isinstance(spec, dict) or not spec:
                continue
            if spec.get("active") is not False:
                return True
    return False


def _tree_is_active(status: Dict[str, Any]) -> bool:
    indicator = status.get("indicator") or {}
    if (
        status.get("is_running") is True
        or status.get("status") in {"running", "waiting", "paused", "aborting"}
        or indicator.get("running")
        or indicator.get("condensing")
        or _plugin_statuses_active(indicator.get("plugin_statuses"))
    ):
        return True
    return any(_tree_is_active(child) for child in status.get("children", []))


def _active_tree_agent_ids(status: Dict[str, Any]) -> set[str]:
    active: set[str] = set()
    agent_id = status.get("agent_id")
    if isinstance(agent_id, str) and agent_id:
        if (
            status.get("is_running") is True
            or status.get("status") in {"running", "waiting", "paused", "aborting"}
            or _plugin_statuses_active(status.get("plugin_statuses"))
        ):
            active.add(agent_id)
    indicator = status.get("indicator")
    if isinstance(indicator, dict):
        for running_id in indicator.get("running") or []:
            if isinstance(running_id, str) and running_id:
                active.add(running_id)
        condensing = indicator.get("condensing")
        if isinstance(condensing, dict):
            for cid, val in condensing.items():
                if isinstance(cid, str) and cid and val:
                    active.add(cid)
        elif isinstance(condensing, list):
            for cid in condensing:
                if isinstance(cid, str) and cid:
                    active.add(cid)
        plugin_statuses = indicator.get("plugin_statuses")
        if isinstance(plugin_statuses, dict):
            for pid, bucket in plugin_statuses.items():
                if isinstance(pid, str) and pid and _plugin_statuses_active({pid: bucket}):
                    active.add(pid)
    for child in status.get("children") or []:
        if isinstance(child, dict):
            active |= _active_tree_agent_ids(child)
    return active


def _all_child_nodes(children: Any) -> Dict[str, Dict[str, Any]]:
    nodes: Dict[str, Dict[str, Any]] = {}
    if not isinstance(children, list):
        return nodes
    for child in children:
        if not isinstance(child, dict):
            continue
        cid = child.get("agent_id")
        if isinstance(cid, str) and cid:
            nodes[cid] = child
        nodes.update(_all_child_nodes(child.get("children")))
    return nodes


def _status_has_known_activity_metadata(status: Dict[str, Any]) -> bool:
    if isinstance(status.get("children"), list) and status["children"]:
        return True
    indicator = status.get("indicator")
    if not isinstance(indicator, dict):
        return False
    return bool(
        indicator.get("running")
        or indicator.get("condensing")
        or _plugin_statuses_active(indicator.get("plugin_statuses"))
    )


class MasoStreamMixin:
    """SSE stream reader, settlement monitor, and reconnect catch-up for MasoHttpSession."""

    _active_liveness_poll_s: float = 30.0
    _status_retry_delays: Tuple[float, ...] = (0.05, 0.1, 0.2, 0.4)
    _stream_reconnect_delays: Tuple[float, ...] = (0.05, 0.1, 0.2, 0.4)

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
        root_id = status.get("agent_id")
        if not isinstance(root_id, str) or not root_id:
            return False
        raw_ind = status.get("indicator")
        indicator: Dict[str, Any] = raw_ind if isinstance(raw_ind, dict) else {}
        raw_running = indicator.get("running")
        running_ids: List[Any] = raw_running if isinstance(raw_running, list) else []
        condensing = indicator.get("condensing")
        root_condensing = root_id in condensing if isinstance(condensing, (dict, list)) else False
        if (
            status.get("is_running") is not False
            or status.get("status") != "idle"
            or root_id in running_ids
            or root_condensing
        ):
            return False
        return _tree_is_active(status)

    async def _request_status_with_retry(self, generation: int) -> Dict[str, Any]:
        delays = self._status_retry_delays
        attempt = 0
        while True:
            try:
                status = await self._request("GET", self._path("status"))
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
            if not isinstance(status, dict) or status.get("agent_id") != self._root_agent_id:
                raise RuntimeError("MASO returned invalid settlement status")
            self._last_known_status = status
            return status

    def _can_reconnect_with_status(self, status: Dict[str, Any]) -> bool:
        if self._tree_end is not None or self._has_active_subagents():
            tracked_subagents = {aid for aid in self._active_agents if aid != self._root_agent_id}
            known_children = _all_child_nodes(status.get("children"))
            known_ids = set(known_children.keys()) | _active_tree_agent_ids(status)
            if tracked_subagents and not tracked_subagents.issubset(known_ids):
                return False
            if _tree_is_active(status):
                return True
            if tracked_subagents and tracked_subagents.issubset(known_children.keys()):
                return True
            if not tracked_subagents and status.get("status") == "idle":
                return True
            return False
        return _status_has_known_activity_metadata(status)

    def _emit_caught_up_response(
        self,
        generation: int,
        *,
        agent_id: str,
        content: str,
        reasoning: str = "",
        block_id: Optional[str] = None,
        usage: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not content and not reasoning:
            return
        if block_id and block_id in self._seen_block_ids:
            return
        if content and content in self._agent_seen_contents.get(agent_id, set()):
            if block_id:
                self._seen_block_ids.add(block_id)
            return
        self._root_started = True
        if not self._tree_open:
            self._tree_open = True
            self._queue_event(generation, "hub_tree_started", {})
        payload: Dict[str, Any] = {
            "agent_id": agent_id,
            "content": content,
        }
        if reasoning:
            payload["reasoning_content"] = reasoning
        if block_id:
            payload["id"] = block_id
        if isinstance(usage, dict) and usage:
            payload["usage"] = usage
        self._process_stream_event(generation, "post_llm_response", payload)

    def _emit_caught_up_message_dict(
        self, generation: int, default_agent_id: str, msg: Any
    ) -> None:
        if not isinstance(msg, dict):
            return
        role = msg.get("role")
        raw_aid = msg.get("agent_id")
        agent_id: str = raw_aid if isinstance(raw_aid, str) and raw_aid else default_agent_id
        if role == "assistant":
            raw_content = msg.get("content")
            content: str = raw_content if isinstance(raw_content, str) else ""
            raw_reasoning = msg.get("reasoning_content")
            reasoning: str = raw_reasoning if isinstance(raw_reasoning, str) else ""
            raw_block_id = msg.get("id")
            block_id: Optional[str] = raw_block_id if isinstance(raw_block_id, str) else None
            raw_usage = msg.get("usage")
            usage: Optional[Dict[str, Any]] = raw_usage if isinstance(raw_usage, dict) else None
            self._emit_caught_up_response(
                generation,
                agent_id=agent_id,
                content=content,
                reasoning=reasoning,
                block_id=block_id,
                usage=usage,
            )
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict) and isinstance(tc.get("tool_call_id"), str):
                    self._process_stream_event(
                        generation,
                        "tool_use",
                        {
                            "agent_id": agent_id,
                            "tool_call_id": tc["tool_call_id"],
                            "tool": tc.get("tool", "unknown"),
                            "args": tc.get("args", {}),
                        },
                    )
        elif role == "tool" and isinstance(msg.get("tool_call_id"), str):
            self._process_stream_event(
                generation,
                "tool_result",
                {
                    "agent_id": agent_id,
                    "tool_call_id": msg["tool_call_id"],
                    "tool": msg.get("tool", "unknown"),
                    "output": msg.get("output", ""),
                    "success": msg.get("success", True),
                },
            )

    def _reconcile_reconnect_state(
        self,
        generation: int,
        indicator_data: Dict[str, Any],
        status_snapshot: Optional[Dict[str, Any]],
        indicator_active: set[str],
    ) -> None:
        remote_active = set(indicator_active)
        if isinstance(status_snapshot, dict):
            remote_active |= _active_tree_agent_ids(status_snapshot)
        known_children = _all_child_nodes(
            status_snapshot.get("children") if isinstance(status_snapshot, dict) else None
        )
        for cid, child_node in known_children.items():
            if isinstance(child_node.get("messages"), list):
                for msg in child_node["messages"]:
                    self._emit_caught_up_message_dict(generation, cid, msg)
            last_msg = child_node.get("last_message")
            block_id = child_node.get("block_id")
            if isinstance(last_msg, str) and last_msg.strip():
                self._emit_caught_up_response(
                    generation,
                    agent_id=cid,
                    content=last_msg,
                    block_id=block_id if isinstance(block_id, str) else None,
                )
            if cid in self._active_agents and cid not in remote_active:
                self._active_agents.discard(cid)
                self._activity_serial += 1
                self._queue_event(
                    generation,
                    "agent_end",
                    {
                        "agent_id": cid,
                        "stop_reason": child_node.get("stop_reason") or "completed",
                    },
                )
            elif cid in remote_active and cid not in self._active_agents:
                self._active_agents.add(cid)
                self._activity_serial += 1
                if not self._tree_open:
                    self._tree_open = True
                    self._queue_event(generation, "hub_tree_started", {})
                self._queue_event(generation, "agent_start", {"agent_id": cid})
        if isinstance(status_snapshot, dict) and isinstance(self._root_agent_id, str):
            if isinstance(status_snapshot.get("messages"), list):
                for msg in status_snapshot["messages"]:
                    self._emit_caught_up_message_dict(generation, self._root_agent_id, msg)
            root_last_msg = status_snapshot.get("last_message")
            root_block_id = status_snapshot.get("block_id")
            if isinstance(root_last_msg, str) and root_last_msg.strip():
                self._emit_caught_up_response(
                    generation,
                    agent_id=self._root_agent_id,
                    content=root_last_msg,
                    block_id=root_block_id if isinstance(root_block_id, str) else None,
                )
            if self._root_agent_id in remote_active:
                if self._root_agent_id not in self._active_agents:
                    self._active_agents.add(self._root_agent_id)
                    self._activity_serial += 1
                    self._queue_event(generation, "agent_start", {"agent_id": self._root_agent_id})
                self._tree_end = None
            else:
                self._active_agents.discard(self._root_agent_id)
                if self._awaiting_message_id is None and self._tree_end is None:
                    self._tree_end = {
                        "agent_id": self._root_agent_id,
                        "stop_reason": status_snapshot.get("stop_reason") or "completed",
                    }
        if isinstance(status_snapshot, dict) and isinstance(
            status_snapshot.get("pending_confirmations"), list
        ):
            for conf in status_snapshot["pending_confirmations"]:
                if not isinstance(conf, dict):
                    continue
                call_id = conf.get("tool_call_id")
                aid = conf.get("agent_id") or self._root_agent_id
                if (
                    isinstance(call_id, str)
                    and call_id
                    and isinstance(aid, str)
                    and aid
                    and call_id not in self._pending_confirmations
                ):
                    self._pending_confirmations[call_id] = aid
                    self._activity_serial += 1
                    self._queue_event(generation, "confirmation_required", conf)
        self._active_agents = remote_active
        self._root_started = self._root_started or bool(self._active_agents)
        if self._active_agents or (
            isinstance(status_snapshot, dict) and _tree_is_active(status_snapshot)
        ):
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
        root = data.get("agent_id") == self._root_agent_id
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
                if self._last_known_status is not None:
                    for aid in _active_tree_agent_ids(self._last_known_status):
                        if aid != self._root_agent_id:
                            self._active_agents.add(aid)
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
        agent_id = data.get("agent_id")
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
            await asyncio.sleep(0.25)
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
        prev_last_id = self._last_sse_event_id or 0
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
                        break
                    if not baseline:
                        if not is_reconnect:
                            if cur_id is not None and cur_id > 0:
                                self._baseline_sse_signatures.add(
                                    (cur_id, cur_kind, json.dumps(data, sort_keys=True))
                                )
                        else:
                            if cur_kind == "in_flight_snapshot":
                                if self._accept_events and self._root_started:
                                    for stream_entry in data.get("streams") or []:
                                        if isinstance(stream_entry, dict) and isinstance(
                                            stream_entry.get("agent_id"), str
                                        ):
                                            saw_live_event = True
                                            self._queue_event(
                                                generation,
                                                "llm_token",
                                                {
                                                    "agent_id": stream_entry["agent_id"],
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
                                    saw_live_event = True
                                    self._process_stream_event(
                                        generation, cur_kind, data, event_id=cur_id
                                    )
                                continue
                    if cur_kind == "indicator_snapshot":
                        baseline = True
                        active = set(data.get("running", []))
                        plugin_statuses = data.get("plugin_statuses")
                        if isinstance(plugin_statuses, dict):
                            for aid, bucket in plugin_statuses.items():
                                if (
                                    isinstance(aid, str)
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
                                if isinstance(aid, str) and aid and val:
                                    active.add(aid)
                        elif isinstance(condensing, list):
                            for aid in condensing:
                                if isinstance(aid, str) and aid:
                                    active.add(aid)
                        if is_reconnect:
                            self._reconcile_reconnect_state(
                                generation, data, status_snapshot, active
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
                                if isinstance(stream_entry, dict) and isinstance(
                                    stream_entry.get("agent_id"), str
                                ):
                                    saw_live_event = True
                                    self._queue_event(
                                        generation,
                                        "llm_token",
                                        {
                                            "agent_id": stream_entry["agent_id"],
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
                                if rec.get("agent_id") == self._root_agent_id:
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
