"""Cursor official Python SDK bridge transport (opt-in behind feature flag).

Implements :class:`CursorSdkSession`, a persistent provider transport backed by
``cursor_sdk.AsyncClient.launch_bridge`` and :class:`cursor_sdk.AsyncAgent`.
Default Cursor Chat transport remains ``CursorSession`` (``agent acp``); this
transport is selected only when ``session.cursor_transport == "sdk"`` or the
Cursor SDK transport environment flag is enabled.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

import httpx
from cursor_sdk import (
    AgentOptions,
    AsyncAgent,
    AsyncClient,
    AsyncRun,
    CustomTool,
    CustomToolContext,
    LocalAgentOptions,
    LocalAgentStoreConfig,
    RunResult,
    SDKAssistantMessage,
    SDKImage,
    SDKStatusMessage,
    SDKSummaryMessage,
    SDKSystemMessage,
    SDKTaskMessage,
    SDKThinkingMessage,
    SDKToolUseMessage,
    SDKUsageMessage,
    SendOptions,
    ShellOutputDeltaUpdate,
    ShellToolCallDeltaUpdate,
    SummaryCompletedUpdate,
    SummaryStartedUpdate,
    TextBlock,
    TextDeltaUpdate,
    ThinkingDeltaUpdate,
    ToolApprovalDecision,
    ToolApprovalRequest,
    ToolApproved,
    ToolCallCompletedUpdate,
    ToolCallStartedUpdate,
    ToolRejected,
    ToolUseBlock,
    TurnEndedUpdate,
    UnsupportedRunOperationError,
    UserMessage,
)
from cursor_sdk._vendor import resolve_bridge_path

from ....models import ChatMode, ManagedSession, StreamCapabilities, StreamModeOption
from .cursor_helpers import (
    _build_pending_question_actions,
    _cursor_config_root,
    _format_acp_error_text,
)
from .cursor_sdk_helpers import (
    _BUILT_IN_ASK_QUESTION_TOOL,
    _HUB_ASK_USER_SYSTEM_PROMPT_APPEND,
    _SDK_BRIDGE_STARTUP_TIMEOUT_S,
    _SDK_CANCEL_CONFIRM_TIMEOUT_S,
    DEFAULT_CURSOR_SDK_MODEL,
    HUB_ASK_USER_INPUT_SCHEMA,
    HUB_ASK_USER_TOOL_NAME,
    _coerce_raw_questions,
    _decision_from_permission_outcome,
    _derive_sdk_tool_kind_and_title,
    _format_approval_prompt,
    _is_hub_ask_user_tool_call,
    _is_hub_ask_user_tool_name,
    _legacy_acp_store_exists,
    _normalize_sdk_usage_payload,
    _question_result_from_outcome,
    _resolve_sdk_api_key,
    _session_update_chunk,
    _unwrap_sdk_tool_result,
    cursor_sdk_state_root,
    cursor_sdk_transport_enabled,
)
from .process import ProcessSession

logger = logging.getLogger(__name__)


class CursorSdkSession(ProcessSession):
    """Persistent Cursor Chat session backed by ``cursor-sdk``'s AsyncClient bridge."""

    adapter_id = "cursor-sdk"
    schema_version = 1

    def __init__(
        self,
        session: ManagedSession,
        conversation_id_persist: Optional[Callable[[str], None]] = None,
        seed_history: Optional[str] = None,
        on_seed_consumed: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        super().__init__(
            session,
            conversation_id_persist=conversation_id_persist,
            seed_history=seed_history,
            on_seed_consumed=on_seed_consumed,
        )
        # Do not reinterpret an unverified conversation ID or a legacy ACP
        # session ID (backed by ~/.cursor/acp-sessions/<sid>/store.db) as an
        # SDK agent ID.
        if not self._conversation_id_verified or (
            isinstance(self._conversation_id, str)
            and self._conversation_id
            and _legacy_acp_store_exists(self.session, self._conversation_id, cwd=self._cwd)
        ):
            self._conversation_id = None
            self._conversation_id_verified = False
        self._start_lock = asyncio.Lock()
        self._cancel_lock = asyncio.Lock()
        self._suppress_active_turn_updates = False
        self._restart_before_send = False
        self._launch_fingerprint: Optional[str] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._sdk_http_client: Optional[httpx.AsyncClient] = None
        self._sdk_client: Optional[AsyncClient] = None
        self._sdk_agent: Optional[AsyncAgent] = None
        self._sdk_agent_id: Optional[str] = None
        self._active_run: Optional[AsyncRun] = None
        self._run_task: Optional[asyncio.Task[None]] = None
        self._notification_queue: asyncio.Queue[Tuple[int, Optional[Dict[str, Any]]]] = (
            asyncio.Queue()
        )
        self._staged_images: List[Tuple[str, str]] = []
        self._pending_permissions: Dict[Any, Dict[str, Any]] = {}
        self._pending_permission_futures: Dict[Any, asyncio.Future[ToolApprovalDecision]] = {}
        self._pending_questions: Dict[Any, Dict[str, Any]] = {}
        self._pending_question_futures: Dict[Any, asyncio.Future[Dict[str, Any]]] = {}
        self._resolved_question_results: Dict[str, Dict[str, Any]] = {}
        self._question_call_ids: set[str] = set()
        self._approval_call_ids: set[str] = set()
        self._next_callback_seq = 0
        self._saw_text_deltas = False
        self._saw_thinking_deltas = False
        self._streamed_text = ""
        self._latest_usage: Optional[Dict[str, Any]] = None
        self._shell_output_by_call_id: Dict[str, Dict[str, str]] = {}
        self._seen_subagent_ids: set[str] = set()
        self._pending_rotation: Optional[Tuple[str, AsyncAgent]] = None

    @property
    def active_thread_id(self) -> Optional[str]:
        return self._sdk_agent_id or self._conversation_id

    def _selected_model(self) -> Optional[str]:
        cursor_model = self.session.env.get("CURSOR_MODEL")
        if isinstance(cursor_model, str) and cursor_model.strip():
            return cursor_model.strip()
        return None

    def _sdk_model(self) -> str:
        return self._selected_model() or DEFAULT_CURSOR_SDK_MODEL

    def current_model(self) -> Optional[str]:
        return self._selected_model()

    def current_fast(self) -> bool:
        model = self._selected_model()
        if not model:
            return False
        return model.endswith("-fast") or "fast=true" in model.lower()

    def _resolve_bridge_binary(self) -> Optional[str]:
        try:
            bridge_path = resolve_bridge_path()
        except Exception:
            return None
        if not isinstance(bridge_path, str) or not bridge_path.strip():
            return None
        if os.path.isfile(bridge_path) or shutil.which(bridge_path) is not None:
            return bridge_path
        return None

    def _build_command(self) -> List[str]:
        bridge_path = self._resolve_bridge_binary()
        return [bridge_path] if bridge_path else ["cursor-sdk-bridge"]

    def capabilities(self) -> StreamCapabilities:
        bridge_path = self._resolve_bridge_binary()
        binary_available = bridge_path is not None
        if not binary_available:
            self._last_error = "cursor-sdk-bridge binary not found"
        elif self._last_error and self._last_error.startswith(
            ("provider binary not found", "cursor-sdk-bridge binary not found")
        ):
            self._last_error = None
        available_modes = self.available_modes()
        mode_supported = self._current_mode in {item.id for item in available_modes}
        return StreamCapabilities(
            structured=binary_available and self._last_error is None and mode_supported,
            adapter_id=self.adapter_id,
            schema_version=self.schema_version,
            sources=[],
            supports_approval_ui=self.supports_approval_ui,
            supports_tool_timeline=self.supports_tool_timeline,
            supports_images=self.supports_images,
            available_modes=available_modes,
            current_mode=self._current_mode,
            supports_dynamic_modes=len(available_modes) > 1,
            available_models=self._available_models,
            supports_goals=self.supports_goals,
            goal_execution_owner=self.goal_execution_owner,
            goal_usage_quality=self.goal_usage_quality,
            current_model=self.current_model(),
            current_reasoning_effort=self.current_reasoning_effort(),
            current_fast=self.current_fast(),
            metadata_cacheable=self._metadata_cacheable,
        )

    def available_modes(self) -> List[StreamModeOption]:
        return [self._runtime.default_mode(), self._runtime.plan_mode()]

    def _effective_workspace_path(self) -> str:
        return os.path.realpath(self._cwd) if self._cwd else os.getcwd()

    def _local_store_config(self) -> LocalAgentStoreConfig:
        state_root = cursor_sdk_state_root(self.session)
        return LocalAgentStoreConfig(type="jsonl", root_dir=str(state_root))

    def _configuration_fingerprint(self) -> str:
        effective_solo = (
            bool(self.session.solo_mode) and self._current_mode == ChatMode.DEFAULT.value
        )
        material = json.dumps(
            {
                "network": self._provider_network_fingerprint(),
                "model": self._selected_model(),
                "solo": effective_solo,
                "cwd": self._cwd,
                "state_root": str(cursor_sdk_state_root(self.session)),
            },
            sort_keys=True,
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _bridge_is_alive(self) -> bool:
        if self._sdk_client is None:
            return False
        owned_bridge = getattr(self._sdk_client, "_owned_bridge", None)
        if owned_bridge is not None:
            proc = getattr(owned_bridge, "process", None)
            if proc is not None and getattr(proc, "returncode", None) is not None:
                return False
        return True

    def _custom_tools_mapping(self) -> Dict[str, CustomTool]:
        return {
            HUB_ASK_USER_TOOL_NAME: CustomTool(
                name=HUB_ASK_USER_TOOL_NAME,
                description=(
                    "Ask the user one or more structured questions with selectable "
                    "options in Hub Chat and wait for their selection."
                ),
                input_schema=HUB_ASK_USER_INPUT_SCHEMA,
                execute=self._execute_hub_ask_user,
            )
        }

    def _build_agent_options(self) -> AgentOptions:
        workspace = self._effective_workspace_path()
        mode: Any = "plan" if self._current_mode == ChatMode.PLAN.value else "agent"
        local_opts = LocalAgentOptions(
            cwd=workspace,
            store=self._local_store_config(),
            custom_tools=self._custom_tools_mapping(),
            on_tool_approval=self._on_tool_approval,
        )
        return AgentOptions(
            model=self._sdk_model(),
            api_key=_resolve_sdk_api_key(self.session),
            mode=mode,
            local=local_opts,
            disallowed_tools=(_BUILT_IN_ASK_QUESTION_TOOL,),
            system_prompt={"append": _HUB_ASK_USER_SYSTEM_PROMPT_APPEND},
        )

    async def start(self) -> None:
        async with self._start_lock:
            if self._started and self._bridge_is_alive() and self._sdk_agent is not None:
                return
            await self._close_sdk_resources_locked()
            self._loop = asyncio.get_running_loop()
            self._stdout_generation += 1
            workspace = self._effective_workspace_path()
            state_root = cursor_sdk_state_root(self.session)
            await asyncio.to_thread(lambda: state_root.mkdir(parents=True, exist_ok=True))
            store_cfg = LocalAgentStoreConfig(type="jsonl", root_dir=str(state_root))
            api_key = _resolve_sdk_api_key(self.session)
            allow_env_fallback = True if api_key else None
            # The SDK client only calls the loopback bridge. Do not let ambient
            # proxy/NO_PROXY parsing (for example IPv6 CIDR entries) affect it.
            sdk_http_client = httpx.AsyncClient(
                trust_env=False,
                follow_redirects=True,
                timeout=httpx.Timeout(_SDK_BRIDGE_STARTUP_TIMEOUT_S),
            )
            self._sdk_http_client = sdk_http_client
            try:
                client = await AsyncClient.launch_bridge(
                    workspace=workspace,
                    state_root=str(state_root),
                    local=LocalAgentOptions(cwd=workspace, store=store_cfg),
                    timeout=_SDK_BRIDGE_STARTUP_TIMEOUT_S,
                    allow_api_key_env_fallback=allow_env_fallback,
                    http_client=sdk_http_client,
                )
            except BaseException:
                await self._close_sdk_resources_locked()
                raise
            self._sdk_client = client
            try:
                options = self._build_agent_options()
                should_resume = (
                    self._conversation_id_verified
                    and isinstance(self._conversation_id, str)
                    and bool(self._conversation_id)
                )
                if self._required_conversation_id is not None and (
                    not should_resume or self._conversation_id != self._required_conversation_id
                ):
                    raise RuntimeError("the original provider conversation could not be resumed")
                if should_resume and isinstance(self._conversation_id, str):
                    expected_sid = self._conversation_id
                    agent = await AsyncAgent.resume(
                        expected_sid,
                        options,
                        client=client,
                    )
                    if not isinstance(agent.agent_id, str) or agent.agent_id != expected_sid:
                        await self._safe_close_agent(agent)
                        raise RuntimeError(
                            f"Cursor SDK resume returned a different conversation for {expected_sid}: {agent.agent_id!r}"
                        )
                else:
                    agent = await AsyncAgent.create(
                        options,
                        client=client,
                        api_key=api_key,
                    )
            except BaseException as exc:
                self._last_error = f"cursor sdk startup failed: {exc}"
                await self._close_sdk_resources_locked()
                raise
            self._sdk_agent = agent
            self._sdk_agent_id = agent.agent_id
            if isinstance(agent.agent_id, str) and agent.agent_id:
                self._persist_conversation_id(agent.agent_id)
            self._started = True
            self._handshake_complete = True
            self._last_error = None
            self._restart_before_send = False
            self._launch_fingerprint = self._configuration_fingerprint()

    async def _ensure_started(self) -> None:
        if not self._started or not self._bridge_is_alive() or self._sdk_agent is None:
            await self.start()

    async def set_mode(self, mode: str) -> None:
        await super().set_mode(mode)

    def _stage_images(self, images: List[bytes]) -> None:
        if not images:
            return
        for img in images:
            media_type = self._runtime.detect_image_mime(img)
            if media_type is None:
                raise ValueError("unsupported image format or not an image")
            b64 = base64.b64encode(img).decode("ascii")
            self._staged_images.append((media_type, b64))

    def _clear_staged_images(self) -> None:
        self._staged_images.clear()

    async def _enqueue_notification(
        self,
        payload: Optional[Dict[str, Any]],
        *,
        generation: Optional[int] = None,
    ) -> None:
        gen = self._stdout_generation if generation is None else generation
        await self._notification_queue.put((gen, payload))

    def _enqueue_notification_nowait(
        self,
        payload: Optional[Dict[str, Any]],
        *,
        generation: Optional[int] = None,
    ) -> None:
        gen = self._stdout_generation if generation is None else generation
        self._notification_queue.put_nowait((gen, payload))

    async def read_line(self) -> Optional[Dict[str, Any]]:
        while True:
            gen, record = await self._notification_queue.get()
            if gen < self._stdout_generation:
                continue
            self._client_requested_stop = False
            return record

    def _redact_diagnostic_text(self, text: str) -> str:
        try:
            return self._runtime.redact_diagnostic(text)
        except Exception:
            return text

    # ── Custom question tool & tool approval callbacks ───────────────────────
    def _next_req_id(self, prefix: str) -> str:
        self._next_callback_seq += 1
        return f"{prefix}:{self._next_callback_seq}"

    async def _execute_hub_ask_user(
        self,
        args: Mapping[str, Any],
        context: CustomToolContext,
    ) -> Dict[str, Any]:
        running_loop = asyncio.get_running_loop()
        target_loop = self._loop
        if target_loop is not None and target_loop is not running_loop and target_loop.is_running():
            cfut = asyncio.run_coroutine_threadsafe(
                self._handle_hub_ask_user_on_loop(dict(args), context),
                target_loop,
            )
            return await asyncio.wrap_future(cfut, loop=running_loop)
        return await self._handle_hub_ask_user_on_loop(dict(args), context)

    def invoke_hub_ask_user_threadsafe(
        self,
        args: Mapping[str, Any],
        context: Optional[CustomToolContext] = None,
        *,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Thread-safe entry point for invoking ``hub_ask_user`` from a worker thread."""
        if self._loop is None or not self._loop.is_running():
            raise RuntimeError("CursorSdkSession event loop is not running")
        ctx = context or CustomToolContext(tool_call_id="")
        cfut = asyncio.run_coroutine_threadsafe(
            self._handle_hub_ask_user_on_loop(dict(args), ctx),
            self._loop,
        )
        return cfut.result(timeout=timeout)

    async def _handle_hub_ask_user_on_loop(
        self,
        args: Dict[str, Any],
        context: CustomToolContext,
    ) -> Dict[str, Any]:
        from ..cursor_cli_transcript import CursorCliTranscriptAdapter

        raw_call_id = (getattr(context, "tool_call_id", None) or "").strip()
        call_id = raw_call_id or self._next_req_id("ask")
        self._question_call_ids.add(call_id)
        # Idempotent duplicate delivery: if this tool_call_id already resolved,
        # return the cached result; if still awaiting user input, share the future.
        if call_id in self._resolved_question_results:
            return dict(self._resolved_question_results[call_id])
        existing_fut = self._pending_question_futures.get(call_id)
        if existing_fut is not None:
            return await existing_fut
        if self._suppress_active_turn_updates or not self._turn_in_flight:
            return {
                "outcome": "cancelled",
                "reason": "Turn is not active",
                "answers": [],
                "selectedOptionIds": {},
            }
        raw_questions = _coerce_raw_questions(args)
        normalized = CursorCliTranscriptAdapter._normalize_questions(raw_questions)
        if not normalized:
            return {
                "outcome": "skipped",
                "reason": "No actionable questions",
                "answers": [],
                "selectedOptionIds": {},
            }
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
        stored_params: Dict[str, Any] = {
            "title": args.get("title"),
            "questions": raw_questions,
            "toolCallId": call_id,
            "_normalized": normalized,
        }
        self._pending_questions[call_id] = stored_params
        self._pending_question_futures[call_id] = fut
        await self._enqueue_notification(
            {
                "type": "tool_call",
                "subtype": "started",
                "call_id": call_id,
                "tool_call": {
                    "askQuestionToolCall": {
                        "args": {
                            "title": args.get("title"),
                            "questions": raw_questions,
                        }
                    }
                },
            }
        )
        try:
            return await fut
        except asyncio.CancelledError:
            cancelled_res = {
                "outcome": "cancelled",
                "reason": "Cancelled while waiting for user answer",
                "answers": [],
                "selectedOptionIds": {},
            }
            self._resolved_question_results.setdefault(call_id, cancelled_res)
            raise
        finally:
            self._pending_questions.pop(call_id, None)
            self._pending_question_futures.pop(call_id, None)

    async def _on_tool_approval(
        self,
        request: ToolApprovalRequest,
    ) -> ToolApprovalDecision:
        running_loop = asyncio.get_running_loop()
        target_loop = self._loop
        if target_loop is not None and target_loop is not running_loop and target_loop.is_running():
            cfut = asyncio.run_coroutine_threadsafe(
                self._handle_tool_approval_on_loop(request),
                target_loop,
            )
            return await asyncio.wrap_future(cfut, loop=running_loop)
        return await self._handle_tool_approval_on_loop(request)

    def invoke_tool_approval_threadsafe(
        self,
        request: ToolApprovalRequest,
        *,
        timeout: Optional[float] = None,
    ) -> ToolApprovalDecision:
        """Thread-safe entry point for invoking ``on_tool_approval`` from a worker thread."""
        if self._loop is None or not self._loop.is_running():
            raise RuntimeError("CursorSdkSession event loop is not running")
        cfut = asyncio.run_coroutine_threadsafe(
            self._handle_tool_approval_on_loop(request),
            self._loop,
        )
        return cfut.result(timeout=timeout)

    async def _handle_tool_approval_on_loop(
        self,
        request: ToolApprovalRequest,
    ) -> ToolApprovalDecision:
        if self._suppress_active_turn_updates or not self._turn_in_flight:
            return ToolRejected(reason="Turn is not active", interrupt=True)
        kind = getattr(request, "kind", None) or "unknown"
        if self.session.solo_mode and self._current_mode == ChatMode.DEFAULT.value:
            return ToolApproved()
        raw_call_id = (getattr(request, "tool_call_id", None) or "").strip()
        req_key = raw_call_id or self._next_req_id(f"perm_{kind}")
        question_id = req_key if req_key.startswith("permission:") else f"permission:{req_key}"
        self._approval_call_ids.add(question_id)
        if raw_call_id:
            self._approval_call_ids.add(raw_call_id)
        existing_fut = self._pending_permission_futures.get(req_key)
        if existing_fut is not None:
            return await existing_fut
        title, prompt_label = _format_approval_prompt(request)
        card_options = [
            {"id": "allow_once", "label": "Approve"},
            {"id": "reject_once", "label": "Reject"},
            {"id": "reject_interrupt", "label": "Reject & Stop"},
        ]
        choices = {
            "Approve": "allow_once",
            "allow_once": "allow_once",
            "Reject": "reject_once",
            "reject_once": "reject_once",
            "Reject & Stop": "reject_interrupt",
            "reject_interrupt": "reject_interrupt",
        }
        option_kinds = {
            "allow_once": "allow_once",
            "reject_once": "reject_once",
            "reject_interrupt": "reject_once",
        }
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[ToolApprovalDecision] = loop.create_future()
        self._pending_permissions[req_key] = {
            "choices": choices,
            "option_kinds": option_kinds,
            "question_id": question_id,
            "request_kind": kind,
        }
        self._pending_permission_futures[req_key] = fut
        await self._enqueue_notification(
            {
                "type": "tool_call",
                "subtype": "started",
                "call_id": question_id,
                "tool_call": {
                    "askQuestionToolCall": {
                        "args": {
                            "title": title,
                            "questions": [
                                {
                                    "id": question_id,
                                    "prompt": prompt_label,
                                    "options": card_options,
                                    "allowMultiple": False,
                                }
                            ],
                        }
                    }
                },
            }
        )
        try:
            return await fut
        except asyncio.CancelledError:
            return ToolRejected(reason="Approval cancelled", interrupt=True)
        finally:
            self._pending_permissions.pop(req_key, None)
            self._pending_permission_futures.pop(req_key, None)

    async def answer_pending_question(
        self,
        answers: List[Dict[str, Any]],
        *,
        expected_call_id: Optional[str] = None,
    ) -> bool:
        if not self._pending_permissions and not self._pending_questions:
            return False
        actions = _build_pending_question_actions(
            answers,
            expected_call_id,
            self._pending_permissions,
            self._pending_questions,
        )
        if not actions:
            return False
        for req_id, rpc_res, notif in actions:
            perm_fut = self._pending_permission_futures.pop(req_id, None)
            if perm_fut is not None:
                if not perm_fut.done():
                    perm_fut.set_result(_decision_from_permission_outcome(rpc_res))
                await self._enqueue_notification(notif)
                continue
            q_fut = self._pending_question_futures.pop(req_id, None)
            if q_fut is not None:
                tool_result = _question_result_from_outcome(rpc_res)
                self._resolved_question_results[str(req_id)] = tool_result
                if not q_fut.done():
                    q_fut.set_result(tool_result)
                await self._enqueue_notification(notif)
        return True

    def _cancel_all_pending_interactions(
        self,
        reason: str,
        *,
        emit_completed_notifications: bool = False,
    ) -> None:
        for req_id, pdata in list(self._pending_permissions.items()):
            self._pending_permissions.pop(req_id, None)
            pfut = self._pending_permission_futures.pop(req_id, None)
            if pfut is not None and not pfut.done():
                pfut.set_result(ToolRejected(reason=reason, interrupt=True))
            if emit_completed_notifications:
                qid = str(pdata.get("question_id") or f"permission:{req_id}")
                self._enqueue_notification_nowait(
                    {
                        "type": "tool_call",
                        "subtype": "completed",
                        "call_id": qid,
                        "tool_call": {
                            "askQuestionToolCall": {
                                "args": {},
                                "result": {"rejected": reason},
                            }
                        },
                    }
                )
        for req_id, qdata in list(self._pending_questions.items()):
            self._pending_questions.pop(req_id, None)
            qfut = self._pending_question_futures.pop(req_id, None)
            cancelled_payload: Dict[str, Any] = {
                "outcome": "cancelled",
                "reason": reason,
                "answers": [],
                "selectedOptionIds": {},
            }
            self._resolved_question_results[str(req_id)] = cancelled_payload
            if qfut is not None and not qfut.done():
                qfut.set_result(cancelled_payload)
            if emit_completed_notifications:
                call_id_str = str(qdata.get("toolCallId") or req_id)
                self._enqueue_notification_nowait(
                    {
                        "type": "tool_call",
                        "subtype": "completed",
                        "call_id": call_id_str,
                        "tool_call": {
                            "askQuestionToolCall": {
                                "args": {},
                                "result": {"rejected": reason},
                            }
                        },
                    }
                )

    # ── Turn execution & event stream normalization ──────────────────────────
    async def _prepare_for_send(self) -> None:
        if self._turn_in_flight:
            return
        if self._restart_before_send:
            await self.restart_for_recovery()
            return
        if not self._started or not self._bridge_is_alive() or self._sdk_agent is None:
            return
        current = self._configuration_fingerprint()
        if self._launch_fingerprint is None:
            self._launch_fingerprint = current
            return
        if current == self._launch_fingerprint:
            return
        await self._build_provider_env()
        self._runtime.logger().info(
            "cursor sdk restarting after launch configuration changed tab=%s",
            self.session.tab_id,
        )
        await self.restart_for_recovery()

    async def _send_text(self, text: str) -> None:
        try:
            await self._ensure_started()
            self.check_delivery_admission()
            if self._sdk_agent is None:
                raise RuntimeError("Cursor SDK agent is not initialized")
            staged = list(self._staged_images)
            self._staged_images.clear()
            sdk_images = (
                [SDKImage.from_data(b64, media_type) for media_type, b64 in staged]
                if staged
                else None
            )
            user_message = UserMessage(text=text, images=sdk_images)
            self._suppress_active_turn_updates = False
            self._saw_text_deltas = False
            self._saw_thinking_deltas = False
            self._streamed_text = ""
            self._latest_usage = None
            self._shell_output_by_call_id.clear()
            self._seen_subagent_ids.clear()
            gen = self._stdout_generation
            mode: Any = "plan" if self._current_mode == ChatMode.PLAN.value else "agent"
            send_options = SendOptions(
                model=self._selected_model(),
                mode=mode,
                on_delta=lambda update: self._handle_sdk_delta(update, generation=gen),
            )
            run = await self._sdk_agent.send(user_message, send_options)
            self._active_run = run
            sid = getattr(run, "agent_id", None) or self._sdk_agent_id
            if isinstance(sid, str) and sid and self._conversation_id != sid:
                self._persist_conversation_id(sid)
        except asyncio.CancelledError:
            self._clear_staged_images()
            self._end_turn()
            raise
        self._run_task = asyncio.create_task(
            self._consume_run(run, generation=gen),
            name=f"cursor-sdk-run-{self.session.id[:8]}-{gen}",
        )

    def _session_id_for_wire(self) -> str:
        return self._sdk_agent_id or self._conversation_id or self.session.id

    def _handle_sdk_delta(
        self,
        update: Any,
        *,
        generation: Optional[int] = None,
    ) -> None:
        if self._suppress_active_turn_updates or not self._turn_in_flight:
            return
        gen = self._stdout_generation if generation is None else generation
        if gen != self._stdout_generation:
            return
        sid = self._session_id_for_wire()
        if isinstance(update, TextDeltaUpdate) or getattr(update, "type", None) == "text-delta":
            text = getattr(update, "text", "")
            if isinstance(text, str) and text:
                self._saw_text_deltas = True
                self._streamed_text += text
                self._enqueue_notification_nowait(
                    _session_update_chunk(sid, "agent_message_chunk", text),
                    generation=gen,
                )
            return
        if (
            isinstance(update, ThinkingDeltaUpdate)
            or getattr(update, "type", None) == "thinking-delta"
        ):
            text = getattr(update, "text", "")
            if isinstance(text, str) and text:
                self._saw_thinking_deltas = True
                self._enqueue_notification_nowait(
                    _session_update_chunk(sid, "agent_thought_chunk", text),
                    generation=gen,
                )
            return
        if (
            isinstance(update, ShellToolCallDeltaUpdate)
            or getattr(update, "type", None) == "shell-tool-call-delta"
        ):
            call_id = getattr(update, "call_id", "") or ""
            stream_name = getattr(update, "stream", "stdout")
            content = getattr(update, "content", "")
            if isinstance(call_id, str) and call_id and isinstance(content, str) and content:
                buf = self._shell_output_by_call_id.setdefault(
                    call_id, {"stdout": "", "stderr": ""}
                )
                key = "stderr" if stream_name == "stderr" else "stdout"
                buf[key] += content
            return
        if (
            isinstance(update, ShellOutputDeltaUpdate)
            or getattr(update, "type", None) == "shell-output-delta"
        ):
            ev = getattr(update, "event", None)
            if isinstance(ev, Mapping):
                call_id = str(ev.get("callId") or ev.get("call_id") or "")
                data = ev.get("data") or ev.get("content") or ""
                stream_name = ev.get("stream") or "stdout"
                if call_id and isinstance(data, str) and data:
                    buf = self._shell_output_by_call_id.setdefault(
                        call_id, {"stdout": "", "stderr": ""}
                    )
                    key = "stderr" if stream_name == "stderr" else "stdout"
                    buf[key] += data
            return
        if (
            isinstance(update, ToolCallStartedUpdate)
            or getattr(update, "type", None) == "tool-call-started"
        ):
            call_id = getattr(update, "call_id", "") or ""
            tool_call = getattr(update, "tool_call", None)
            self._emit_tool_delta(
                call_id=str(call_id),
                tool_call=tool_call,
                subtype="started",
                generation=gen,
            )
            return
        if (
            isinstance(update, ToolCallCompletedUpdate)
            or getattr(update, "type", None) == "tool-call-completed"
        ):
            call_id = getattr(update, "call_id", "") or ""
            tool_call = getattr(update, "tool_call", None)
            self._emit_tool_delta(
                call_id=str(call_id),
                tool_call=tool_call,
                subtype="completed",
                generation=gen,
            )
            return
        if isinstance(update, TurnEndedUpdate) or getattr(update, "type", None) == "turn-ended":
            normalized_usage = _normalize_sdk_usage_payload(getattr(update, "usage", None))
            if normalized_usage is not None:
                self._latest_usage = normalized_usage
            return
        if (
            isinstance(update, SummaryStartedUpdate)
            or getattr(update, "type", None) == "summary-started"
        ):
            self._enqueue_notification_nowait(
                {
                    "type": "acp_status",
                    "state": "reconnecting",
                    "text": "Summarizing conversation context...",
                },
                generation=gen,
            )
            return
        if (
            isinstance(update, SummaryCompletedUpdate)
            or getattr(update, "type", None) == "summary-completed"
        ):
            self._enqueue_notification_nowait(
                {
                    "type": "acp_status",
                    "state": "connected",
                    "text": "Conversation context summarized.",
                },
                generation=gen,
            )
            return

    def _emit_tool_delta(
        self,
        *,
        call_id: str,
        tool_call: Any,
        subtype: str,
        generation: int,
    ) -> None:
        if not call_id or call_id in self._question_call_ids:
            return
        if isinstance(tool_call, Mapping):
            mcp_tc = tool_call.get("mcpToolCall")
            if isinstance(mcp_tc, Mapping):
                mcp_args = mcp_tc.get("args")
                if isinstance(mcp_args, Mapping) and _is_hub_ask_user_tool_call(None, mcp_args):
                    self._question_call_ids.add(call_id)
                    return
            if any(str(k).endswith("ToolCall") for k in tool_call.keys()):
                self._enqueue_notification_nowait(
                    {
                        "type": "tool_call",
                        "subtype": subtype,
                        "call_id": call_id,
                        "tool_call": dict(tool_call),
                    },
                    generation=generation,
                )
                return
            name = str(
                tool_call.get("type")
                or tool_call.get("name")
                or tool_call.get("toolName")
                or "Tool"
            )
            raw_args = tool_call.get("args")
            args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
            if _is_hub_ask_user_tool_call(name, args):
                self._question_call_ids.add(call_id)
                return
            result = tool_call.get("result")
            status = "in_progress" if subtype == "started" else "completed"
            self._enqueue_acp_tool_update(
                call_id=call_id,
                name=name,
                args=args,
                status=status,
                result=result,
                generation=generation,
            )

    def _enqueue_acp_tool_update(
        self,
        *,
        call_id: str,
        name: str,
        args: Mapping[str, Any],
        status: str,
        result: Any = None,
        generation: int,
    ) -> None:
        if (
            not call_id
            or call_id in self._question_call_ids
            or _is_hub_ask_user_tool_call(name, args)
        ):
            if call_id:
                self._question_call_ids.add(call_id)
            return
        kind, title, raw_input = _derive_sdk_tool_kind_and_title(name, args)
        raw_output: Any = None
        if status in {"completed", "failed"}:
            raw_output, result_failed = _unwrap_sdk_tool_result(
                result,
                shell_output=self._shell_output_by_call_id.get(call_id),
            )
            if result_failed:
                status = "failed"
        update_payload: Dict[str, Any] = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": call_id,
            "title": title,
            "kind": kind,
            "status": status,
            "rawInput": raw_input,
        }
        if raw_output is not None:
            update_payload["rawOutput"] = raw_output
        self._enqueue_notification_nowait(
            {
                "method": "session/update",
                "params": {
                    "sessionId": self._session_id_for_wire(),
                    "update": update_payload,
                },
            },
            generation=generation,
        )

    def _handle_sdk_message(
        self,
        msg: Any,
        *,
        generation: int,
    ) -> None:
        if self._suppress_active_turn_updates or not self._turn_in_flight:
            return
        if generation != self._stdout_generation:
            return
        # Allow fake/test streams to yield InteractionUpdate items directly
        # from `run.stream()` without invoking `SendOptions.on_delta`.
        if isinstance(
            msg,
            (
                TextDeltaUpdate,
                ThinkingDeltaUpdate,
                ToolCallStartedUpdate,
                ToolCallCompletedUpdate,
                ShellOutputDeltaUpdate,
                ShellToolCallDeltaUpdate,
                TurnEndedUpdate,
                SummaryStartedUpdate,
                SummaryCompletedUpdate,
            ),
        ) or (
            getattr(msg, "type", None)
            in {
                "text-delta",
                "thinking-delta",
                "tool-call-started",
                "tool-call-completed",
                "shell-output-delta",
                "shell-tool-call-delta",
                "turn-ended",
                "summary-started",
                "summary-completed",
            }
        ):
            self._handle_sdk_delta(msg, generation=generation)
            return
        sid = self._session_id_for_wire()
        msg_type = getattr(msg, "type", None)
        if isinstance(msg, SDKSystemMessage) or msg_type == "system":
            agent_id = getattr(msg, "agent_id", None)
            if isinstance(agent_id, str) and agent_id and not self._sdk_agent_id:
                self._sdk_agent_id = agent_id
                self._persist_conversation_id(agent_id)
            return
        if isinstance(msg, SDKThinkingMessage) or msg_type == "thinking":
            text = getattr(msg, "text", "")
            if isinstance(text, str) and text and not self._saw_thinking_deltas:
                self._enqueue_notification_nowait(
                    _session_update_chunk(sid, "agent_thought_chunk", text),
                    generation=generation,
                )
            return
        if isinstance(msg, SDKAssistantMessage) or msg_type == "assistant":
            inner = getattr(msg, "message", None)
            content = getattr(inner, "content", None) if inner is not None else None
            if isinstance(content, (list, tuple)):
                for block in content:
                    btype = getattr(block, "type", None)
                    if isinstance(block, TextBlock) or btype == "text":
                        btext = getattr(block, "text", "")
                        if not isinstance(btext, str) or not btext:
                            continue
                        if not self._saw_text_deltas:
                            self._streamed_text += btext
                            self._enqueue_notification_nowait(
                                _session_update_chunk(sid, "agent_message_chunk", btext),
                                generation=generation,
                            )
                        elif btext.startswith(self._streamed_text) and len(btext) > len(
                            self._streamed_text
                        ):
                            suffix = btext[len(self._streamed_text) :]
                            self._streamed_text = btext
                            self._enqueue_notification_nowait(
                                _session_update_chunk(sid, "agent_message_chunk", suffix),
                                generation=generation,
                            )
                    elif isinstance(block, ToolUseBlock) or btype == "tool_use":
                        tc_id = str(getattr(block, "id", "") or "")
                        tc_name = str(getattr(block, "name", "") or "Tool")
                        tc_input = getattr(block, "input", None)
                        args_dict = dict(tc_input) if isinstance(tc_input, Mapping) else {}
                        self._enqueue_acp_tool_update(
                            call_id=tc_id,
                            name=tc_name,
                            args=args_dict,
                            status="in_progress",
                            generation=generation,
                        )
            return
        if isinstance(msg, SDKToolUseMessage) or msg_type == "tool_call":
            call_id = str(getattr(msg, "call_id", "") or "")
            name = str(getattr(msg, "name", "") or "Tool")
            raw_status = str(getattr(msg, "status", "running") or "running").lower()
            raw_args = getattr(msg, "args", None)
            args_dict = dict(raw_args) if isinstance(raw_args, Mapping) else {}
            result = getattr(msg, "result", None)
            if raw_status == "running":
                acp_status = "in_progress"
            elif raw_status == "error":
                acp_status = "failed"
            else:
                acp_status = "completed"
            self._enqueue_acp_tool_update(
                call_id=call_id,
                name=name,
                args=args_dict,
                status=acp_status,
                result=result,
                generation=generation,
            )
            return
        if isinstance(msg, SDKTaskMessage) or msg_type == "task":
            sub_id = str(getattr(msg, "run_id", None) or getattr(msg, "agent_id", None) or "task")
            raw_status = str(getattr(msg, "status", "") or "").lower()
            task_text = getattr(msg, "text", None)
            if raw_status in {"completed", "finished", "done", "success"}:
                state = "completed"
                update_kind = "subagent_state_update"
            elif raw_status in {"error", "failed"}:
                state = "failed"
                update_kind = "subagent_state_update"
            elif raw_status in {"cancelled", "canceled", "aborted"}:
                state = "cancelled"
                update_kind = "subagent_state_update"
            else:
                state = "active"
                update_kind = (
                    "subagent_spawned"
                    if sub_id not in self._seen_subagent_ids
                    else "subagent_state_update"
                )
                self._seen_subagent_ids.add(sub_id)
            update_obj: Dict[str, Any] = {
                "sessionUpdate": update_kind,
                "subagentSessionId": sub_id,
                "state": state,
            }
            if isinstance(task_text, str) and task_text.strip():
                update_obj["task"] = task_text.strip()
            self._enqueue_notification_nowait(
                {
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": update_obj,
                    },
                },
                generation=generation,
            )
            return
        if isinstance(msg, SDKUsageMessage) or msg_type == "usage":
            normalized_usage = _normalize_sdk_usage_payload(getattr(msg, "usage", None))
            if normalized_usage is not None:
                self._latest_usage = normalized_usage
            return
        if isinstance(msg, SDKSummaryMessage) or msg_type == "summary":
            status = str(getattr(msg, "status", "") or "").lower()
            if status == "running":
                self._enqueue_notification_nowait(
                    {
                        "type": "acp_status",
                        "state": "reconnecting",
                        "text": "Summarizing conversation context...",
                    },
                    generation=generation,
                )
            elif status == "completed":
                self._enqueue_notification_nowait(
                    {
                        "type": "acp_status",
                        "state": "connected",
                        "text": "Conversation context summarized.",
                    },
                    generation=generation,
                )
            return
        if isinstance(msg, SDKStatusMessage) or msg_type == "status":
            status_val = str(getattr(msg, "status", "") or "").upper()
            text = getattr(msg, "message", None)
            if status_val == "WAITING_FOR_BACKGROUND_WORK" and isinstance(text, str) and text:
                self._enqueue_notification_nowait(
                    {
                        "type": "acp_status",
                        "state": "reconnecting",
                        "text": text,
                    },
                    generation=generation,
                )

    def _extract_usage_dict(self, result: Optional[RunResult]) -> Optional[Dict[str, Any]]:
        if result is not None:
            normalized = _normalize_sdk_usage_payload(getattr(result, "usage", None))
            if normalized is not None:
                return normalized
        if isinstance(self._latest_usage, Mapping) and self._latest_usage:
            return dict(self._latest_usage)
        return None

    async def _consume_run(self, run: AsyncRun, *, generation: int) -> None:
        sid = self._session_id_for_wire()
        try:
            stream_fn = getattr(run, "stream", None)
            if callable(stream_fn):
                async for msg in stream_fn():
                    if self._suppress_active_turn_updates or generation != self._stdout_generation:
                        break
                    self._handle_sdk_message(msg, generation=generation)
            result: Optional[RunResult] = None
            wait_fn = getattr(run, "wait", None)
            if callable(wait_fn):
                result = await wait_fn()
            if self._suppress_active_turn_updates or generation != self._stdout_generation:
                return
            self._cancel_all_pending_interactions(
                "Run finished before pending interaction resolved",
                emit_completed_notifications=True,
            )
            status = str(getattr(result, "status", "finished") or "finished").lower()
            usage_dict = self._extract_usage_dict(result)
            if status in {"cancelled", "canceled", "aborted"}:
                payload: Dict[str, Any] = {"type": "turn_ended", "status": "aborted"}
                if usage_dict:
                    payload["usage"] = usage_dict
                await self._enqueue_notification(payload, generation=generation)
                return
            if status in {"error", "failed", "expired"}:
                raw_err = (
                    getattr(result, "error_message", None)
                    or getattr(result, "error_code", None)
                    or getattr(result, "result", None)
                    or f"Cursor SDK run ended with status={status}"
                )
                err_msg = self._redact_diagnostic_text(_format_acp_error_text(str(raw_err)))
                err_payload: Dict[str, Any] = {
                    "type": "result",
                    "subtype": "error",
                    "is_error": True,
                    "error": err_msg,
                    "session_id": sid,
                }
                if usage_dict:
                    err_payload["usage"] = usage_dict
                await self._enqueue_notification(err_payload, generation=generation)
                return
            final_text = getattr(result, "result", None) if result is not None else None
            if (
                isinstance(final_text, str)
                and final_text
                and not self._saw_text_deltas
                and not self._streamed_text
            ):
                self._streamed_text = final_text
                await self._enqueue_notification(
                    _session_update_chunk(sid, "agent_message_chunk", final_text),
                    generation=generation,
                )
            ok_payload: Dict[str, Any] = {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": sid,
            }
            if usage_dict:
                ok_payload["usage"] = usage_dict
            await self._enqueue_notification(ok_payload, generation=generation)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._suppress_active_turn_updates or generation != self._stdout_generation:
                return
            self._cancel_all_pending_interactions(
                "Run failed with exception",
                emit_completed_notifications=True,
            )
            if not self._bridge_is_alive():
                self._restart_before_send = True
            err_msg = self._redact_diagnostic_text(_format_acp_error_text(str(exc)))
            await self._enqueue_notification(
                {
                    "type": "result",
                    "subtype": "error",
                    "is_error": True,
                    "error": err_msg,
                    "session_id": sid,
                },
                generation=generation,
            )
        finally:
            if self._active_run is run:
                self._active_run = None

    # ── Cancellation, rotation & lifecycle cleanup ───────────────────────────
    async def cancel_active_turn(self) -> None:
        async with self._cancel_lock:
            if not self._turn_in_flight:
                return
            self._suppress_active_turn_updates = True
            try:
                self._cancel_all_pending_interactions("Turn cancelled")
                while not self._notification_queue.empty():
                    try:
                        self._notification_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                run = self._active_run
                if run is not None:
                    cancel_fn = getattr(run, "cancel", None)
                    if callable(cancel_fn):
                        try:
                            res = cancel_fn()
                            if inspect.isawaitable(res):
                                await res
                        except UnsupportedRunOperationError:
                            pass
                        except Exception:
                            logger.debug(
                                "Cursor SDK run.cancel() raised during cancel_active_turn for %s",
                                self.session.id,
                                exc_info=True,
                            )
                if self._run_task is not None and not self._run_task.done():
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(self._run_task),
                            timeout=_SDK_CANCEL_CONFIRM_TIMEOUT_S,
                        )
                    except (asyncio.TimeoutError, Exception):
                        self._run_task.cancel()
                        try:
                            await self._run_task
                        except (asyncio.CancelledError, Exception):
                            pass
                        self._restart_before_send = True
            finally:
                if self._run_task is not None and not self._run_task.done():
                    self._run_task.cancel()
                    try:
                        await self._run_task
                    except (asyncio.CancelledError, Exception):
                        pass
                self._run_task = None
                self._active_run = None
                self._clear_staged_images()
                self._delivery_uncertain = False
                self._submission_outcome_uncertain = False
                self._end_turn()
                self._finalize_cancelled_turn_retention(bool(self._conversation_id_verified))

    async def rotate_conversation(self) -> str:
        await self._ensure_started()
        if self._sdk_client is None:
            raise RuntimeError("Cursor SDK client is not initialized")
        if self._pending_rotation is not None:
            _, stale_agent = self._pending_rotation
            self._pending_rotation = None
            await self._safe_close_agent(stale_agent)
        api_key = _resolve_sdk_api_key(self.session)
        new_agent = await AsyncAgent.create(
            self._build_agent_options(),
            client=self._sdk_client,
            api_key=api_key,
        )
        if not isinstance(new_agent.agent_id, str) or not new_agent.agent_id:
            await self._safe_close_agent(new_agent)
            raise RuntimeError("Cursor SDK agent creation returned no agent_id")
        self._pending_rotation = (new_agent.agent_id, new_agent)
        return new_agent.agent_id

    def adopt_rotated_conversation(self, conversation_id: str) -> None:
        if self._pending_rotation is None or self._pending_rotation[0] != conversation_id:
            raise RuntimeError(f"{self.adapter_id} has no matching prepared rotation")
        _, new_agent = self._pending_rotation
        self._pending_rotation = None
        old_agent = self._sdk_agent
        if old_agent is not None and old_agent is not new_agent:
            if self._sdk_client is not None and getattr(old_agent, "agent_id", None):
                try:
                    unregister = getattr(self._sdk_client, "_unregister_custom_tools", None)
                    if callable(unregister):
                        unregister(old_agent.agent_id)
                except Exception:
                    pass
            try:
                loop = self._loop or asyncio.get_running_loop()
                if loop.is_running():
                    loop.create_task(self._safe_close_agent(old_agent))
            except RuntimeError:
                pass
        self._sdk_agent = new_agent
        self._sdk_agent_id = conversation_id
        self._adopt_rotated_conversation_id(conversation_id)

    async def discard_rotated_conversation(self, conversation_id: str) -> None:
        if self._pending_rotation is not None and self._pending_rotation[0] == conversation_id:
            _, stale_agent = self._pending_rotation
            self._pending_rotation = None
            await self._safe_close_agent(stale_agent)

    async def _safe_close_agent(self, agent: Optional[AsyncAgent]) -> None:
        if agent is None:
            return
        try:
            close_fn = getattr(agent, "close", None)
            if callable(close_fn):
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
        except Exception:
            logger.debug("Cursor SDK agent.close() failed during cleanup", exc_info=True)

    async def _close_sdk_resources_locked(self) -> None:
        self._cancel_all_pending_interactions("Session stopped")
        if self._run_task is not None and not self._run_task.done():
            self._run_task.cancel()
            try:
                await self._run_task
            except (asyncio.CancelledError, Exception):
                pass
        self._run_task = None
        self._active_run = None
        if self._pending_rotation is not None:
            _, rot_agent = self._pending_rotation
            self._pending_rotation = None
            await self._safe_close_agent(rot_agent)
        agent = self._sdk_agent
        self._sdk_agent = None
        self._sdk_agent_id = None
        if agent is not None:
            await self._safe_close_agent(agent)
        client = self._sdk_client
        self._sdk_client = None
        if client is not None:
            try:
                aclose_fn = getattr(client, "aclose", None) or getattr(client, "close", None)
                if callable(aclose_fn):
                    res = aclose_fn()
                    if inspect.isawaitable(res):
                        await res
            except Exception:
                logger.debug("Cursor SDK client.aclose() failed during cleanup", exc_info=True)
        http_client = self._sdk_http_client
        self._sdk_http_client = None
        if http_client is not None:
            try:
                await http_client.aclose()
            except Exception:
                logger.debug(
                    "Cursor SDK loopback httpx client close failed during cleanup",
                    exc_info=True,
                )

    async def aclose(self) -> None:
        """Close the Cursor SDK agent and bridge client."""
        await self.stop()

    async def stop(self) -> None:
        async with self._start_lock:
            retired_gen = self._stdout_generation
            self._stdout_generation += 1
            self._clear_staged_images()
            await self._close_sdk_resources_locked()
            self._started = False
            self._handshake_complete = False
            self._suppress_active_turn_updates = False
            self._delivery_uncertain = False
            self._submission_outcome_uncertain = False
            self._end_turn()
            self._enqueue_notification_nowait(None, generation=retired_gen)
