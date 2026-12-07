"""CursorSession implementation via the persistent ``agent acp`` JSON-RPC server."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import uuid
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Tuple,
)

from ....models import ChatMode, ManagedSession, StreamModeOption
from ..fork_seed import discard_seed_sidecar, read_seed_sidecar, write_seed_sidecar
from ..provider_network import ProviderNetworkError
from .contracts import ProviderRpcError
from .cursor_helpers import (
    _ACP_PRELOAD_PATH,
    _CONTENT_POLICY_HINT,
    _CONTENT_POLICY_REFUSAL_SUBSTR,
    _build_pending_question_actions,
    _cursor_config_root,
    _cursor_inline_error,
    _cursor_runtime_record,
    _ensure_acp_meta_file,
    _extract_permission_detail,
    _format_acp_error_text,
    _has_no_prior_turns,
    _inject_acp_preload_env,
    _is_empty_acp_shell,
    _is_recovered_acp_update,
    _migrate_legacy_cli_store_for_acp,
    _parse_cursor_model_spec,
    _read_acp_committed_turn_count,
    _recover_seed_history_from_store,
    _resolve_config_option_updates,
)
from .process import ProcessSession

# Cold ACP session initialization loads Cursor's server config, managed skills,
# and model catalog once per persistent process, which can exceed the 10s
# one-shot handshake grace over a corporate proxy.
_ACP_SESSION_INIT_TIMEOUT_S = 60.0
_ACP_CANCEL_CONFIRM_TIMEOUT_S = 10.0
_ACP_STARTUP_RETRY_DELAY_S = 0.25
_ACP_EXIT_DIAGNOSTIC_TIMEOUT_S = 2.25
_ACP_STARTUP_REQUESTS = ("initialize", "session/load")
_ACP_TRANSIENT_NETWORK_MARKERS = (
    "econnreset",
    "etimedout",
    "eai_again",
    "econnrefused",
    "connection reset by peer",
)


class _AcpConnectionClosed(RuntimeError):
    def __init__(
        self, message: str, retry_category: Optional[str], *, diagnostics_waited: bool = False
    ) -> None:
        self.retry_category = retry_category
        self.diagnostics_waited = diagnostics_waited
        super().__init__(message)


class _AcpStartupRetry(RuntimeError):
    def __init__(self, method: str, category: str, code: Optional[int] = None) -> None:
        self.method = method
        self.category = category
        self.code = code
        super().__init__(f"Cursor ACP {method}: {category} (RPC code {code})")


class CursorSession(ProcessSession):
    """Cursor Agent native persistent transport via ``agent acp`` JSON-RPC stdio.

    ``start`` launches ``agent --trust [--yolo] [--model <slug>] acp``, runs the
    ACP ``initialize`` handshake, and creates (``session/new``) or loads
    (``session/load``) the session so ``sharedServices``, skills, server config,
    and HTTP/2 connection pools stay warm across turns.

    Images are passed directly as base64 ``{type: "image", data, mimeType}``
    blocks in ``session/prompt``, and ``cursor/ask_question`` /
    ``session/request_permission`` server->client RPCs are answered in-turn via
    :meth:`answer_pending_question`.
    """

    adapter_id = "cursor-native"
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
        self._start_lock = asyncio.Lock()
        self._cancel_lock = asyncio.Lock()
        self._stdin_lock = asyncio.Lock()
        self._jsonrpc_id = 0
        self._acp_session_id: Optional[str] = None
        self._acp_turns_before_prompt: int = 0
        self._launch_fingerprint: Optional[str] = None
        self._applied_mode: Optional[str] = None
        self._applied_model: Optional[str] = None
        self._acp_config_options: List[Dict[str, Any]] = []
        self._acp_available_models: List[Dict[str, Any]] = []
        self._replaying_history = False
        self._suppress_active_turn_updates = False
        self._prompt_task: Optional[asyncio.Task[None]] = None
        self._pending_requests: Dict[int, asyncio.Future[Dict[str, Any]]] = {}
        self._pending_questions: Dict[Any, Dict[str, Any]] = {}
        self._pending_permissions: Dict[Any, Dict[str, Any]] = {}
        self._notification_queue: asyncio.Queue[Tuple[int, Optional[Dict[str, Any]]]] = (
            asyncio.Queue()
        )
        self._staged_images: List[Tuple[str, str]] = []
        self._pending_rotation: Optional[str] = None
        self._defer_initial_adoption = False
        self._turn_error_emitted = False
        self._transient_turn_error: Optional[str] = None
        self._transient_turn_recovered = False
        self._restart_before_send = False

    @property
    def active_thread_id(self) -> Optional[str]:
        return self._acp_session_id or self._conversation_id

    def _selected_model(self) -> Optional[str]:
        cursor_model = self.session.env.get("CURSOR_MODEL")
        if isinstance(cursor_model, str) and cursor_model.strip():
            return cursor_model.strip()
        return None

    def current_model(self) -> Optional[str]:
        return self._selected_model()

    def current_fast(self) -> bool:
        model = self._selected_model()
        if not model:
            return False
        return model.endswith("-fast") or "fast=true" in model.lower()

    def _build_command(self) -> List[str]:
        cmd = ["agent", "--trust"]
        model = self._selected_model()
        if model:
            cmd.extend(["--model", model])
        # Plan mode enforces read-only via session/set_mode ("plan"); keep
        # --yolo enabled only when solo_mode is active in default mode.
        if self.session.solo_mode and self._current_mode == ChatMode.DEFAULT.value:
            cmd.append("--yolo")
        cmd.append("acp")
        return cmd

    def available_modes(self) -> List[StreamModeOption]:
        if self._runtime.help_confirms_plan_mode("agent", "--mode"):
            return [self._runtime.default_mode(), self._runtime.plan_mode()]
        return [self._runtime.default_mode()]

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
            },
            sort_keys=True,
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    async def _prepare_for_send(self) -> None:
        if self._turn_in_flight:
            return
        if self._restart_before_send:
            await self.restart_for_recovery()
            return
        if not self._started or self._process is None:
            return
        current = self._configuration_fingerprint()
        if self._launch_fingerprint is None:
            self._launch_fingerprint = current
            return
        if current == self._launch_fingerprint:
            return
        await self._build_provider_env()
        self._runtime.logger().info(
            "cursor acp restarting after launch configuration changed tab=%s",
            self.session.tab_id,
        )
        await self.restart_for_recovery()

    async def start(self) -> None:
        async with self._start_lock:
            if (
                self._started
                and self._process is not None
                and self._process.returncode is None
                and self._reader_task is not None
                and not self._reader_task.done()
                and (self._acp_session_id is not None or self._defer_initial_adoption)
            ):
                return

            if self._process is not None or self._reader_task is not None:
                await self._terminate_process()
            self._started = False
            self._acp_session_id = None
            self._applied_mode = None
            self._applied_model = None
            self._acp_config_options = []
            self._acp_available_models = []
            self._pending_questions.clear()
            self._pending_permissions.clear()

            for attempt in range(2):
                cmd = self._build_command()
                fingerprint = self._configuration_fingerprint()
                provider_env = await self._build_provider_env()
                if self._configuration_fingerprint() != fingerprint:
                    if attempt == 0:
                        continue
                    self._last_error = (
                        "provider network configuration changed repeatedly during preflight"
                    )
                    raise ProviderNetworkError(self._last_error)
                try:
                    self._process = await self._spawn_subprocess(
                        cmd, _inject_acp_preload_env(provider_env)
                    )
                except FileNotFoundError:
                    self._last_error = f"provider binary not found: {cmd[0]}"
                    raise
                except OSError as exc:
                    self._last_error = f"failed to launch provider: {exc}"
                    raise
                self._stderr_buffer = b""
                self._exit_error = None
                reader_generation = self._stdout_generation
                self._reader_task = asyncio.create_task(self._drain_stdout(reader_generation))
                self._stderr_task = asyncio.create_task(self._drain_stderr())
                phase = "initialization"
                try:
                    await self._initialize_protocol()
                    configuration_changed = self._configuration_fingerprint() != fingerprint
                    if not configuration_changed:
                        phase = "session setup"
                        await self._initialize_session(
                            provider_env, allow_session_new_fallback=attempt > 0
                        )
                except _AcpStartupRetry as exc:
                    await self._terminate_process()
                    stderr = self._runtime.redact_diagnostic(
                        self._stderr_buffer.decode("utf-8", errors="replace").strip()
                    )
                    if stderr:
                        exc.args = (f"{exc}: {_format_acp_error_text(stderr)}",)
                    if await self._retry_startup(exc, attempt):
                        continue
                    raise RuntimeError(self._last_error) from None
                except asyncio.CancelledError:
                    await self._terminate_process()
                    raise
                except Exception as exc:
                    self._last_error = f"cursor acp {phase} failed: {exc}"
                    await self._terminate_process()
                    raise RuntimeError(self._last_error) from exc
                if configuration_changed:
                    await self._terminate_process()
                    if attempt == 0:
                        continue
                    self._last_error = (
                        "provider network configuration changed repeatedly during startup"
                    )
                    raise ProviderNetworkError(self._last_error)
                self._started = True
                self._handshake_complete = True
                self._last_error = None
                self._restart_before_send = False
                self._launch_fingerprint = fingerprint
                return

    async def _retry_startup(self, error: _AcpStartupRetry, attempt: int) -> bool:
        self._last_error = str(error)
        self._runtime.logger().warning(
            "cursor acp startup failure tab=%s phase=%s category=%s rpc_code=%s retry=%s detail=%s",
            self.session.tab_id,
            error.method,
            error.category,
            error.code,
            attempt == 0,
            error,
        )
        if attempt == 0:
            await asyncio.sleep(_ACP_STARTUP_RETRY_DELAY_S * (2**attempt))
            return True
        return False

    async def _startup_request(self, method: str, params: Dict[str, Any], timeout: float) -> Any:
        try:
            return await self._send_request(method, params, timeout=timeout)
        except ProviderRpcError as exc:
            detail = str(exc).lower()
            if exc.code == -32603 and "failed to initialize session services" in detail:
                raise _AcpStartupRetry(
                    method, "session_services_initialization", exc.code
                ) from None
            if (
                method == "session/load"
                and exc.code == -32603
                and "failed to load session" in detail
            ):
                raise _AcpStartupRetry(method, "session_load_failed", exc.code) from None
            if exc.code in (-32603, -32000, -32001):
                if any(marker in detail for marker in ("sqlite_busy", "database is locked")):
                    raise _AcpStartupRetry(method, "sqlite_busy", exc.code) from None
                if any(marker in detail for marker in _ACP_TRANSIENT_NETWORK_MARKERS):
                    raise _AcpStartupRetry(method, "network_unavailable", exc.code) from None
            self._runtime.logger().warning(
                "cursor acp startup failure tab=%s phase=%s category=rpc_rejected rpc_code=%s retry=False",
                self.session.tab_id,
                method,
                exc.code,
            )
            raise ProviderRpcError(
                f"Cursor ACP {method} was rejected (RPC code {exc.code})", code=exc.code
            ) from None
        except (RuntimeError, TimeoutError) as exc:
            timed_out = isinstance(exc, TimeoutError)
            if not (
                timed_out
                or isinstance(exc, _AcpConnectionClosed)
                or isinstance(exc.__cause__, (BrokenPipeError, ConnectionResetError))
            ):
                raise
            proc = self._process
            reader = self._reader_task
            if (
                reader is not None
                and self._exit_error is None
                and not (isinstance(exc, _AcpConnectionClosed) and exc.diagnostics_waited)
                and (not timed_out or (proc is not None and proc.returncode is not None))
            ):
                # A write can fail before stdout EOF and stderr have been drained.
                # Let the same process supply its diagnostic before deciding to retry.
                await asyncio.wait({reader}, timeout=_ACP_EXIT_DIAGNOSTIC_TIMEOUT_S)
            if self._exit_error is None and proc is not None and proc.returncode is not None:
                # A descendant may inherit stdout and prevent the reader from reaching EOF.
                self._record_process_exit_error(proc.returncode)
            if timed_out and self._exit_error is None:
                raise _AcpStartupRetry(method, "request timed out") from None
            closed = self._connection_closed_error(str(exc))
            if closed.retry_category is not None:
                raise _AcpStartupRetry(method, closed.retry_category) from None
            self._runtime.logger().warning(
                "cursor acp startup failure tab=%s phase=%s category=process_exit retry=False",
                self.session.tab_id,
                method,
            )
            raise closed from None

    def _record_process_exit_error(self, returncode: int) -> None:
        if returncode == 0:
            return
        stderr = self._runtime.redact_diagnostic(
            self._stderr_buffer.decode("utf-8", errors="ignore").strip()
        )
        stderr = _format_acp_error_text(stderr)
        self._exit_error = f"provider exited with code {returncode}" + (
            f": {stderr}" if stderr else ""
        )

    def _connection_closed_error(self, fallback: str) -> _AcpConnectionClosed:
        if self._exit_error is None or not self._stderr_buffer.strip():
            return _AcpConnectionClosed(self._exit_error or fallback, "connection closed")
        if any(marker in self._exit_error.lower() for marker in _ACP_TRANSIENT_NETWORK_MARKERS):
            return _AcpConnectionClosed(self._exit_error, "network_unavailable")
        return _AcpConnectionClosed(self._exit_error, None)

    async def stop(self) -> None:
        async with self._start_lock:
            self._staged_images = []
            self._pending_rotation = None
            self._pending_questions.clear()
            self._pending_permissions.clear()
            prompt_task = self._prompt_task
            self._prompt_task = None
            if prompt_task is not None and not prompt_task.done():
                prompt_task.cancel()
            await super().stop()
            if prompt_task is not None:
                try:
                    await prompt_task
                except (asyncio.CancelledError, Exception):
                    pass
            self._acp_session_id = None
            self._applied_mode = None
            self._applied_model = None
            self._acp_config_options = []
            self._acp_available_models = []
            self._suppress_active_turn_updates = False
            self._delivery_uncertain = False
            self._submission_outcome_uncertain = False

    async def _initialize_protocol(self) -> None:
        init_params = {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
                "subagents": {},
                "_meta": {"parameterizedModelPicker": True},
            },
            "clientInfo": {"name": "claude-hub", "version": "1.0.0"},
        }
        await self._startup_request("initialize", init_params, self._runtime.startup_grace_s())

    def _capture_session_metadata(self, resp: Any) -> None:
        if not isinstance(resp, dict):
            return
        raw_opts = resp.get("configOptions")
        if isinstance(raw_opts, list):
            self._acp_config_options = [opt for opt in raw_opts if isinstance(opt, dict)]
        models_obj = resp.get("models")
        if isinstance(models_obj, dict):
            avail = models_obj.get("availableModels")
            if isinstance(avail, list):
                self._acp_available_models = [item for item in avail if isinstance(item, dict)]

    def _available_acp_base_model_ids(self) -> set[str]:
        ids: set[str] = set()
        for opt in self._acp_config_options:
            if opt.get("id") != "model":
                continue
            raw_options = opt.get("options")
            if isinstance(raw_options, list):
                for item in raw_options:
                    if isinstance(item, dict) and isinstance(item.get("value"), str):
                        val = item["value"].strip()
                        if val:
                            ids.add(val)
        for item in self._acp_available_models:
            raw_id = item.get("modelId")
            if isinstance(raw_id, str) and raw_id.strip():
                ids.add(raw_id.strip())
        return ids

    async def _apply_acp_config_option(
        self, sid: str, config_id: str, value: str, *, is_model: bool = False
    ) -> bool:
        previous_error = self._last_error
        try:
            resp = await self._send_request(
                "session/set_config_option",
                {"sessionId": sid, "configId": config_id, "value": value},
                timeout=_ACP_SESSION_INIT_TIMEOUT_S,
            )
            self._capture_session_metadata(resp)
            return True
        except ProviderRpcError as exc:
            if exc.code == -32601 and is_model:
                self._last_error = previous_error
                await self._send_request(
                    "session/set_model",
                    {"sessionId": sid, "modelId": value},
                    timeout=_ACP_SESSION_INIT_TIMEOUT_S,
                )
                return True
            if exc.code in (-32601, -32602):
                self._last_error = previous_error
                self._runtime.logger().warning(
                    "cursor acp session/set_config_option rejected %s=%s (%s)",
                    config_id,
                    value,
                    exc,
                )
                return False
            raise

    async def _discard_recovery_seed(self) -> None:
        discard_seed_sidecar(self.session.workspace_id, self.session.id)

    async def _initialize_session(
        self, provider_env: Dict[str, str], *, allow_session_new_fallback: bool = False
    ) -> None:
        cwd = os.path.realpath(self._cwd) if self._cwd else os.getcwd()
        pending: Optional[str] = None
        no_prior_turns = True
        sidecar_seed: Optional[str] = None
        fallback_load_error: Optional[_AcpStartupRetry] = None
        if (
            not self._defer_initial_adoption
            and self._conversation_id
            and self._conversation_id_verified
        ):
            sid = self._conversation_id
            await asyncio.to_thread(_migrate_legacy_cli_store_for_acp, sid, cwd, provider_env)
            pending = (
                getattr(self, "_cursor_unsubmitted_turn_id", None)
                if self._send_lock.locked()
                else None
            )
            sidecar_seed = await asyncio.to_thread(
                read_seed_sidecar, self.session.workspace_id, self.session.id
            )
            if sidecar_seed and (not self._seed_history or self._seed_history_injected):
                self._seed_history = sidecar_seed
                self._seed_history_injected = False
                if self._on_seed_consumed is None:
                    self._on_seed_consumed = self._discard_recovery_seed
            has_unconsumed_seed = bool(
                (self._seed_history and not self._seed_history_injected) or sidecar_seed
            )
            no_prior_turns = await _has_no_prior_turns(self.session, pending)
            empty_shell = (
                self._required_conversation_id is None
                and await asyncio.to_thread(_is_empty_acp_shell, sid, cwd, provider_env)
                and (no_prior_turns or has_unconsumed_seed)
            )
            if not empty_shell:
                self._replaying_history = True
                loaded_resp: Any = None
                try:
                    try:
                        loaded_resp = await self._startup_request(
                            "session/load",
                            {"sessionId": sid, "cwd": cwd, "mcpServers": []},
                            _ACP_SESSION_INIT_TIMEOUT_S,
                        )
                    except _AcpStartupRetry as exc:
                        can_fallback = (
                            allow_session_new_fallback
                            and self._required_conversation_id is None
                            and exc.category
                            in ("session_services_initialization", "session_load_failed")
                            and self._process is not None
                            and self._process.returncode is None
                        )
                        if not can_fallback:
                            raise
                        if exc.category == "session_services_initialization":
                            await asyncio.sleep(_ACP_STARTUP_RETRY_DELAY_S * 2)
                            try:
                                loaded_resp = await self._startup_request(
                                    "session/load",
                                    {"sessionId": sid, "cwd": cwd, "mcpServers": []},
                                    _ACP_SESSION_INIT_TIMEOUT_S,
                                )
                            except _AcpStartupRetry as retry_exc:
                                if (
                                    retry_exc.category
                                    in ("session_services_initialization", "session_load_failed")
                                    and self._process is not None
                                    and self._process.returncode is None
                                ):
                                    fallback_load_error = retry_exc
                                else:
                                    raise
                        else:
                            fallback_load_error = exc
                except ProviderRpcError as exc:
                    raise RuntimeError(
                        f"could not resume Cursor conversation {sid}: {exc}"
                    ) from exc
                finally:
                    self._replaying_history = False
                if fallback_load_error is None:
                    if isinstance(loaded_resp, dict) and loaded_resp.get("sessionId", sid) != sid:
                        raise RuntimeError(
                            f"Cursor session/load returned a different conversation for {sid}"
                        )
                    self._acp_session_id = sid
                    self._capture_session_metadata(loaded_resp)
                    await self._ensure_session_model()
                    await self._ensure_session_mode()
                    return
                self._runtime.logger().warning(
                    "cursor acp session/load failed after retries tab=%s session=%s category=%s; falling back to session/new",
                    self.session.tab_id,
                    sid,
                    fallback_load_error.category,
                )

        if self._required_conversation_id is not None:
            raise RuntimeError("the original provider conversation could not be resumed")

        try:
            resp = await self._send_request(
                "session/new",
                {"cwd": cwd, "mcpServers": []},
                timeout=_ACP_SESSION_INIT_TIMEOUT_S,
            )
            new_sid = resp.get("sessionId") if isinstance(resp, dict) else None
            if not isinstance(new_sid, str) or not new_sid:
                raise RuntimeError("cursor acp session/new returned no sessionId")
        except Exception:
            if fallback_load_error is not None:
                self._last_error = str(fallback_load_error)
                raise fallback_load_error from None
            raise
        self._capture_session_metadata(resp)
        if self._defer_initial_adoption:
            self._pending_rotation = new_sid
            return
        self._acp_session_id = new_sid
        await self._ensure_session_model()
        await self._ensure_session_mode()
        if fallback_load_error is not None:
            recovered_seed = await _recover_seed_history_from_store(
                self.session,
                pending,
                existing_seed=(
                    self._seed_history if not self._seed_history_injected else sidecar_seed
                ),
            )
            if isinstance(recovered_seed, str) and recovered_seed:
                await asyncio.to_thread(
                    write_seed_sidecar,
                    self.session.workspace_id,
                    self.session.id,
                    recovered_seed,
                )
                self._seed_history = recovered_seed
                self._seed_history_injected = False
                if self._on_seed_consumed is None:
                    self._on_seed_consumed = self._discard_recovery_seed
                self._persist_conversation_id(new_sid)
            elif no_prior_turns:
                self._persist_conversation_id(new_sid)
        else:
            self._persist_conversation_id(new_sid)
        # Fresh provider conversation needs first-turn Hub runtime guidance.
        self._hub_runtime_guidance_injected = False

    async def _ensure_session_model(self) -> None:
        """Re-apply ``CURSOR_MODEL`` after ``session/load`` or ``session/new``.

        ``agent acp``'s ``loadSession`` resets the in-memory ``modelManager``
        to the SQLite store's ``lastUsedModel``, and ``newSession``'s
        ``syncCurrentSelectionWithParameterizedModels`` collapses legacy CLI
        slugs (such as ``example-model-high``) to the base model's saved/default
        parameters when startup parameterized probing times out. When the ACP
        server advertises parameterized ``configOptions``, resolve ``CURSOR_MODEL``
        into its base model ID and parameter options via
        ``session/set_config_option``; otherwise fall back to ``session/set_model``.
        """
        if not self._acp_session_id:
            return
        model = self._selected_model()
        if not model or self._applied_model == model:
            return
        sid = self._acp_session_id
        available_base_ids = self._available_acp_base_model_ids()
        if available_base_ids:
            base_id, desired_params = _parse_cursor_model_spec(model, available_base_ids)
            if base_id is not None:
                model_opt = next(
                    (opt for opt in self._acp_config_options if opt.get("id") == "model"),
                    None,
                )
                current_base = (
                    model_opt.get("currentValue") if isinstance(model_opt, dict) else None
                )
                if current_base != base_id:
                    await self._apply_acp_config_option(sid, "model", base_id, is_model=True)
                for config_id, target_val in _resolve_config_option_updates(
                    desired_params, self._acp_config_options
                ):
                    await self._apply_acp_config_option(sid, config_id, target_val, is_model=False)
                self._applied_model = model
                return

        previous_error = self._last_error
        try:
            await self._send_request(
                "session/set_model",
                {"sessionId": sid, "modelId": model},
                timeout=_ACP_SESSION_INIT_TIMEOUT_S,
            )
            self._applied_model = model
        except ProviderRpcError as exc:
            if exc.code in (-32601, -32602):
                self._last_error = previous_error
                # Older ACP builds without session/set_model (-32601) or custom/unlisted
                # CLI slugs rejected by the ACP picker (-32602) still honor --model.
                if exc.code == -32602:
                    self._runtime.logger().warning(
                        "cursor acp session/set_model rejected %s (%s); keeping CLI --model",
                        model,
                        exc,
                    )
                self._applied_model = model
                return
            raise

    async def _ensure_session_mode(self) -> None:
        if not self._acp_session_id:
            return
        acp_mode = "plan" if self._current_mode == ChatMode.PLAN.value else "agent"
        if self._applied_mode == acp_mode:
            return
        await self._send_request(
            "session/set_mode",
            {"sessionId": self._acp_session_id, "modeId": acp_mode},
            timeout=self._runtime.startup_grace_s(),
        )
        self._applied_mode = acp_mode

    async def set_mode(self, mode: str) -> None:
        previous_mode = self._current_mode
        await super().set_mode(mode)
        if self._started and self._process is not None and self._acp_session_id:
            # Switching into/out of plan mode when solo_mode is True changes
            # whether --yolo may be active on the underlying ACP server.
            if self.session.solo_mode and (
                (previous_mode == ChatMode.PLAN.value) != (mode == ChatMode.PLAN.value)
            ):
                await self.restart_for_recovery()
            else:
                await self._ensure_session_mode()

    async def rotate_conversation(self) -> str:
        if not self._started or self._process is None:
            self._pending_rotation = None
            self._defer_initial_adoption = True
            try:
                await self.start()
            finally:
                self._defer_initial_adoption = False
            if self._pending_rotation is not None:
                return self._pending_rotation
        cwd = os.path.realpath(self._cwd) if self._cwd else os.getcwd()
        resp = await self._send_request(
            "session/new",
            {"cwd": cwd, "mcpServers": []},
            timeout=_ACP_SESSION_INIT_TIMEOUT_S,
        )
        new_sid = resp.get("sessionId") if isinstance(resp, dict) else None
        if not isinstance(new_sid, str) or not new_sid:
            raise RuntimeError("cursor-native session/new returned no sessionId")
        self._capture_session_metadata(resp)
        self._pending_rotation = new_sid
        return new_sid

    def adopt_rotated_conversation(self, conversation_id: str) -> None:
        if self._pending_rotation != conversation_id:
            raise RuntimeError("cursor-native has no matching prepared rotation")
        self._adopt_rotated_conversation_id(conversation_id)
        self._acp_session_id = conversation_id
        self._applied_mode = None
        self._applied_model = None
        self._pending_rotation = None

    async def discard_rotated_conversation(self, conversation_id: str) -> None:
        if self._pending_rotation == conversation_id:
            self._pending_rotation = None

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
        self._staged_images = []

    def _read_committed_turn_count(self) -> int:
        sid = self._acp_session_id or self._conversation_id
        cwd = os.path.realpath(self._cwd) if self._cwd else os.getcwd()
        return _read_acp_committed_turn_count(sid, cwd, self._build_env())

    async def _send_text(self, text: str) -> None:
        try:
            if not self._started or self._process is None or not self._acp_session_id:
                await self.start()
            await self._ensure_session_model()
            await self._ensure_session_mode()
            self.check_delivery_admission()

            sid = self._acp_session_id
            if not sid:
                raise RuntimeError("cursor acp session is unavailable")
            self._acp_turns_before_prompt = self._read_committed_turn_count()

            prompt_text = text
            prompt_items: List[Dict[str, Any]] = []
            staged = self._staged_images
            self._staged_images = []
            for mime_type, b64_data in staged:
                prompt_items.append({"type": "image", "mimeType": mime_type, "data": b64_data})
            if prompt_text or not prompt_items:
                prompt_items.append({"type": "text", "text": prompt_text})

            self._suppress_active_turn_updates = False
            self._turn_error_emitted = False
            self._transient_turn_error = None
            self._transient_turn_recovered = False

            prompt_generation = self._stdout_generation
            req_id, future = await self._write_request(
                "session/prompt",
                {"sessionId": sid, "prompt": prompt_items},
            )
            if not self._defer_initial_adoption and self._conversation_id != sid:
                self._persist_conversation_id(sid)
        except asyncio.CancelledError:
            self._clear_staged_images()
            self._end_turn()
            raise
        self._prompt_task = asyncio.create_task(
            self._await_prompt_completion(sid, req_id, future, prompt_generation)
        )

    async def _await_prompt_completion(
        self,
        sid: str,
        req_id: int,
        future: "asyncio.Future[Dict[str, Any]]",
        generation: int,
    ) -> None:
        try:
            response = await future
        except asyncio.CancelledError:
            self._pending_requests.pop(req_id, None)
            raise
        except Exception as exc:
            if not self._suppress_active_turn_updates and self._acp_session_id == sid:
                msg = "" if self._turn_error_emitted else _format_acp_error_text(str(exc))
                if self._transient_turn_error:
                    msg = f"{self._transient_turn_error}; {msg}".rstrip("; ")
                await self._enqueue_notification(
                    {
                        "type": "result",
                        "subtype": "error",
                        "is_error": True,
                        "error": msg,
                        "session_id": sid,
                    },
                    generation=generation,
                )
            return

        if self._suppress_active_turn_updates or self._acp_session_id != sid:
            return

        if "error" in response:
            err_obj = response["error"]
            if isinstance(err_obj, dict):
                detail = err_obj.get("data")
                if isinstance(detail, dict) and isinstance(detail.get("message"), str):
                    err_msg = detail["message"]
                else:
                    err_msg = str(err_obj.get("message") or err_obj)
            else:
                err_msg = str(err_obj)
            err_msg = "" if self._turn_error_emitted else _format_acp_error_text(err_msg)
            if self._transient_turn_error:
                err_msg = f"{self._transient_turn_error}; {err_msg}".rstrip("; ")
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
            return

        result = response.get("result")
        stop_reason = result.get("stopReason") if isinstance(result, dict) else "end_turn"
        usage = result.get("usage") if isinstance(result, dict) else None
        if stop_reason == "cancelled":
            await self._enqueue_notification(
                {"type": "turn_ended", "status": "aborted"}, generation=generation
            )
            return
        if self._turn_error_emitted or (
            self._transient_turn_error and not self._transient_turn_recovered
        ):
            if self._transient_turn_error and not self._transient_turn_recovered:
                self._restart_before_send = True
            payload: Dict[str, Any] = {
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "error": self._transient_turn_error or "",
                "session_id": sid,
            }
            if isinstance(usage, dict):
                payload["usage"] = usage
            await self._enqueue_notification(payload, generation=generation)
            return
        payload = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": sid,
        }
        if isinstance(usage, dict):
            payload["usage"] = usage
        await self._enqueue_notification(payload, generation=generation)

    async def cancel_active_turn(self) -> None:
        async with self._cancel_lock:
            if not self._turn_in_flight:
                return
            self._suppress_active_turn_updates = True
            prompt_task = self._prompt_task
            restart_required = False
            try:
                # Reject any in-flight blocking questions or permissions so the
                # server's prompt handler can unwind promptly on session/cancel.
                pending_q_ids = list(self._pending_questions.keys())
                pending_p_ids = list(self._pending_permissions.keys())
                self._pending_questions.clear()
                self._pending_permissions.clear()
                for q_req_id in pending_q_ids:
                    try:
                        await self._send_jsonrpc_response(
                            q_req_id, result={"outcome": {"outcome": "cancelled"}}
                        )
                    except Exception:
                        pass
                for p_req_id in pending_p_ids:
                    try:
                        await self._send_jsonrpc_response(
                            p_req_id, result={"outcome": {"outcome": "cancelled"}}
                        )
                    except Exception:
                        pass

                # Drain already-queued notifications from the cancelled turn so
                # stale deltas cannot leak into a subsequent turn.
                while not self._notification_queue.empty():
                    gen, item = self._notification_queue.get_nowait()
                    if item is None and gen >= self._stdout_generation:
                        self._notification_queue.put_nowait((gen, None))
                        break

                if (
                    self._started
                    and self._process is not None
                    and self._process.returncode is None
                    and self._acp_session_id
                    and prompt_task is not None
                    and not prompt_task.done()
                ):
                    try:
                        await self._send_notification(
                            "session/cancel", {"sessionId": self._acp_session_id}
                        )
                        await asyncio.wait_for(
                            asyncio.shield(prompt_task), timeout=_ACP_CANCEL_CONFIRM_TIMEOUT_S
                        )
                    except asyncio.CancelledError:
                        restart_required = True
                        raise
                    except Exception:
                        self._runtime.logger().warning(
                            "cursor acp session/cancel did not settle within %.1fs; restarting server",
                            _ACP_CANCEL_CONFIRM_TIMEOUT_S,
                        )
                        restart_required = True
                elif prompt_task is None or prompt_task.done():
                    pass
                else:
                    restart_required = True
            finally:
                if prompt_task is not None and not prompt_task.done():
                    prompt_task.cancel()
                self._prompt_task = None
                self._clear_staged_images()
                self._delivery_uncertain = False
                self._submission_outcome_uncertain = False
                try:
                    if restart_required:
                        try:
                            await asyncio.shield(self.restart_for_recovery())
                        except Exception:
                            self._runtime.logger().exception("cursor acp recovery restart failed")
                finally:
                    turns_after = self._read_committed_turn_count()
                    retained = bool(
                        self._conversation_id_verified
                        and turns_after > self._acp_turns_before_prompt
                    )
                    if turns_after == 0:
                        self._hub_runtime_guidance_injected = False
                        self._dot_hidden_system_pack_delivered = False
                    self._end_turn()
                    self._finalize_cancelled_turn_retention(retained)

    async def _write_stdin_payload(self, payload: bytes) -> None:
        async with self._stdin_lock:
            proc = self._process
            if proc is None or proc.stdin is None:
                raise RuntimeError("cursor acp server is not running")
            proc.stdin.write(payload)
            await proc.stdin.drain()

    async def _write_request(
        self, method: str, params: Dict[str, Any]
    ) -> Tuple[int, "asyncio.Future[Dict[str, Any]]"]:
        if method == "session/prompt":
            self.check_delivery_admission()
        if (
            self._process is None
            or self._process.stdin is None
            or self._process.returncode is not None
            or (self._reader_task is not None and self._reader_task.done())
        ):
            raise self._connection_closed_error("cursor acp server is not running")
        self._jsonrpc_id += 1
        req_id = self._jsonrpc_id
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Dict[str, Any]] = loop.create_future()
        future.add_done_callback(lambda f: None if f.cancelled() else f.exception())
        self._pending_requests[req_id] = future
        request = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
        payload = (json.dumps(request) + "\n").encode("utf-8")
        try:
            await self._write_stdin_payload(payload)
        except (BrokenPipeError, ConnectionResetError, OSError, RuntimeError) as exc:
            self._last_error = f"cursor acp {method} write failed: {exc}"
            if method in _ACP_STARTUP_REQUESTS and isinstance(
                exc, (BrokenPipeError, ConnectionResetError)
            ):
                # The request may have reached ACP before drain detected the broken pipe.
                # Keep its correlation alive for a rejection or the reader's exit signal.
                deadline = loop.time() + _ACP_EXIT_DIAGNOSTIC_TIMEOUT_S
                try:
                    await asyncio.wait({future}, timeout=_ACP_EXIT_DIAGNOSTIC_TIMEOUT_S)
                    if future.done() and not future.cancelled() and future.exception() is None:
                        if "error" in future.result():
                            return req_id, future
                        # A reply alone does not make a disconnected process usable.
                        reader = self._reader_task
                        if reader is not None:
                            await asyncio.wait({reader}, timeout=max(0.0, deadline - loop.time()))
                finally:
                    self._pending_requests.pop(req_id, None)
                raise _AcpConnectionClosed(self._last_error, None, diagnostics_waited=True) from exc
            self._pending_requests.pop(req_id, None)
            raise RuntimeError(self._last_error) from exc
        if (
            self._process is None or self._reader_task is None or self._reader_task.done()
        ) and not future.done():
            self._pending_requests.pop(req_id, None)
            self._last_error = self._exit_error or f"cursor acp {method} failed: server exited"
            raise self._connection_closed_error(self._last_error)
        return req_id, future

    async def _send_request(
        self, method: str, params: Dict[str, Any], *, timeout: Optional[float] = None
    ) -> Any:
        effective_timeout = timeout if timeout is not None else self._runtime.startup_grace_s()
        req_id, future = await self._write_request(method, params)
        try:
            response = await asyncio.wait_for(future, timeout=effective_timeout)
        except asyncio.TimeoutError:
            self._pending_requests.pop(req_id, None)
            self._last_error = f"cursor acp {method} timed out"
            if method in _ACP_STARTUP_REQUESTS:
                raise TimeoutError(self._last_error) from None
            raise RuntimeError(self._last_error) from None
        if "error" in response:
            error = response["error"]
            self._last_error = f"cursor acp {method} error: {error}"
            code = error.get("code") if isinstance(error, dict) else None
            raise ProviderRpcError(self._last_error, code=code if type(code) is int else None)
        return response.get("result")

    async def _send_notification(self, method: str, params: Dict[str, Any]) -> None:
        notification = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }
        payload = (json.dumps(notification) + "\n").encode("utf-8")
        await self._write_stdin_payload(payload)

    async def _send_jsonrpc_response(
        self,
        req_id: Any,
        *,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[Dict[str, Any]] = None,
    ) -> None:
        if self._process is None or self._process.stdin is None:
            raise RuntimeError("question response transport is unavailable")
        response: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            response["error"] = error
        else:
            response["result"] = result if result is not None else {}
        payload = (json.dumps(response) + "\n").encode("utf-8")
        try:
            await self._write_stdin_payload(payload)
        except (BrokenPipeError, ConnectionResetError, OSError, RuntimeError):
            raise RuntimeError("question response delivery is uncertain") from None

    async def _reply_server_request_best_effort(
        self,
        req_id: Any,
        *,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[Dict[str, Any]] = None,
    ) -> None:
        try:
            await self._send_jsonrpc_response(req_id, result=result, error=error)
        except Exception as exc:
            self._runtime.logger().debug(
                "cursor acp best-effort server request reply failed (id=%s): %s", req_id, exc
            )

    async def _handle_server_request(self, record: Dict[str, Any]) -> None:
        method = record.get("method")
        req_id = record.get("id")
        params = record.get("params")
        if self._suppress_active_turn_updates or not self._turn_in_flight:
            if method in {"cursor/ask_question", "session/request_permission"}:
                await self._reply_server_request_best_effort(
                    req_id, result={"outcome": {"outcome": "cancelled"}}
                )
            else:
                await self._reply_server_request_best_effort(
                    req_id, error={"code": -32600, "message": "turn interrupted"}
                )
            return

        if (
            method == "cursor/ask_question"
            and isinstance(req_id, (int, str))
            and isinstance(params, dict)
        ):
            from ..cursor_cli_transcript import CursorCliTranscriptAdapter

            normalized_questions = CursorCliTranscriptAdapter._normalize_questions(
                params.get("questions")
            )
            if not normalized_questions:
                await self._reply_server_request_best_effort(
                    req_id,
                    result={"outcome": {"outcome": "skipped", "reason": "No actionable questions"}},
                )
                return
            call_id = params.get("toolCallId")
            call_id_str = str(call_id) if isinstance(call_id, str) and call_id else f"ask_{req_id}"
            stored_params = {
                **params,
                "toolCallId": call_id_str,
                "_normalized": normalized_questions,
            }
            self._pending_questions[req_id] = stored_params
            await self._enqueue_notification(
                {
                    "type": "tool_call",
                    "subtype": "started",
                    "call_id": call_id_str,
                    "tool_call": {
                        "askQuestionToolCall": {
                            "args": {
                                "title": params.get("title"),
                                "questions": params.get("questions"),
                            }
                        }
                    },
                }
            )
            return

        if (
            method == "cursor/create_plan"
            and isinstance(req_id, (int, str))
            and isinstance(params, dict)
        ):
            await self._reply_server_request_best_effort(
                req_id, result={"outcome": {"outcome": "accepted"}}
            )
            return

        if method in {"cursor/update_todos", "cursor/task", "cursor/generate_image"} and isinstance(
            req_id, (int, str)
        ):
            await self._reply_server_request_best_effort(req_id, result={})
            return

        if (
            method == "session/request_permission"
            and isinstance(req_id, (int, str))
            and isinstance(params, dict)
        ):
            raw_options = params.get("options")
            choices: Dict[str, str] = {}
            option_kinds: Dict[str, str] = {}
            card_options: List[Dict[str, str]] = []
            if isinstance(raw_options, list):
                for opt in raw_options:
                    if not isinstance(opt, dict):
                        continue
                    opt_id = opt.get("optionId")
                    name = opt.get("name")
                    if isinstance(opt_id, str) and opt_id and isinstance(name, str) and name:
                        choices[name] = opt_id
                        choices[opt_id] = opt_id
                        if isinstance(opt.get("kind"), str):
                            option_kinds[opt_id] = opt["kind"]
                        card_options.append({"id": opt_id, "label": name})
            if not card_options:
                await self._reply_server_request_best_effort(
                    req_id, result={"outcome": {"outcome": "cancelled"}}
                )
                return
            # Under solo mode in default mode, auto-approve permission prompts.
            if self.session.solo_mode and self._current_mode == ChatMode.DEFAULT.value:
                allow_opt = next(
                    (
                        opt.get("optionId")
                        for opt in (raw_options or [])
                        if isinstance(opt, dict)
                        and opt.get("kind") in {"allow_once", "allow_always"}
                        and isinstance(opt.get("optionId"), str)
                    ),
                    card_options[0]["id"],
                )
                await self._reply_server_request_best_effort(
                    req_id,
                    result={"outcome": {"outcome": "selected", "optionId": allow_opt}},
                )
                return
            question_id = f"permission:{req_id}"
            tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            title = tool_call.get("title") if isinstance(tool_call, dict) else None
            base_label = str(title) if isinstance(title, str) and title else "Approval required"
            detail_text = (
                _extract_permission_detail(tool_call) if isinstance(tool_call, dict) else ""
            )
            prompt_label = f"{base_label}\n{detail_text}" if detail_text else base_label
            self._pending_permissions[req_id] = {
                "choices": choices,
                "option_kinds": option_kinds,
                "question_id": question_id,
            }
            await self._enqueue_notification(
                {
                    "type": "tool_call",
                    "subtype": "started",
                    "call_id": question_id,
                    "tool_call": {
                        "askQuestionToolCall": {
                            "args": {
                                "title": "Permission",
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
            return

        await self._reply_server_request_best_effort(
            req_id,
            error={"code": -32601, "message": f"Method not found: {method}"},
        )

    async def answer_pending_question(
        self,
        answers: List[Dict[str, Any]],
        *,
        expected_call_id: Optional[str] = None,
    ) -> bool:
        if not self._pending_questions and not self._pending_permissions:
            return False
        actions = _build_pending_question_actions(
            answers,
            expected_call_id,
            self._pending_permissions,
            self._pending_questions,
        )
        for req_id, result, notif in actions:
            await self._send_jsonrpc_response(req_id, result=result)
            await self._enqueue_notification(notif)
        return bool(actions)

    async def _handle_notification(self, record: Dict[str, Any], *, generation: int) -> None:
        if self._replaying_history or self._suppress_active_turn_updates:
            return
        if record.get("method") == "_claude_hub/cursor_runtime":
            params = record.get("params")
            if (
                generation != self._stdout_generation
                or not self.turn_in_flight
                or not isinstance(params, dict)
                or params.get("sessionId") != self._acp_session_id
            ):
                return
            event = _cursor_runtime_record(params, self._runtime.redact_diagnostic)
            if event is not None:
                if event["type"] == "acp_recovered":
                    if self._transient_turn_error:
                        self._transient_turn_recovered = True
                    return
                if event["type"] == "acp_error":
                    self._turn_error_emitted = True
                    self._restart_before_send = event.pop("restart_before_send")
                    # Final diagnostics supersede the earlier inline retry error.
                    self._transient_turn_error = None
                    self._transient_turn_recovered = False
                await self._enqueue_notification(event, generation=generation)
            return
        if record.get("method") != "session/update":
            return
        params = record.get("params")
        if not isinstance(params, dict):
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        session_id = params.get("sessionId")
        # The preload preserves the original terminal error before ACP replaces
        # it with a generic sign-in/plan message. Older CLIs retain this fallback.
        raw_err = _cursor_inline_error(update)
        if raw_err is not None and (not self._acp_session_id or session_id == self._acp_session_id):
            if self._turn_error_emitted:
                return
            if raw_err.startswith("RetriableError:"):
                self._transient_turn_error = _format_acp_error_text(raw_err)
                self._transient_turn_recovered = False
                return
            self._turn_error_emitted = True
            self._restart_before_send = raw_err == "Please sign in to continue"
            await self._enqueue_notification(
                {"type": "acp_error", "message": _format_acp_error_text(raw_err)},
                generation=generation,
            )
            return

        if (
            self._transient_turn_error
            and session_id == self._acp_session_id
            and _is_recovered_acp_update(update)
        ):
            self._transient_turn_recovered = True
        await self._enqueue_notification(record, generation=generation)

    async def _enqueue_notification(
        self, record: Optional[Dict[str, Any]], *, generation: Optional[int] = None
    ) -> None:
        gen = self._stdout_generation if generation is None else generation
        await self._notification_queue.put((gen, record))

    async def read_line(self) -> Optional[Dict[str, Any]]:
        while True:
            gen, record = await self._notification_queue.get()
            if gen < self._stdout_generation:
                continue
            self._client_requested_stop = False
            return record

    async def _drain_stdout(self, generation: Optional[int] = None) -> None:
        my_gen = self._stdout_generation if generation is None else generation
        proc = self._process
        if proc is None or proc.stdout is None:
            return
        buffer = b""
        cancelled = False
        try:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    text = line.decode("utf-8", errors="ignore").strip()
                    if not text:
                        continue
                    try:
                        record = json.loads(text)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    await self._dispatch_stdout_record(record, generation=my_gen)
            if buffer:
                text = buffer.decode("utf-8", errors="ignore").strip()
                if text:
                    try:
                        record = json.loads(text)
                    except json.JSONDecodeError:
                        record = None
                    if isinstance(record, dict):
                        await self._dispatch_stdout_record(record, generation=my_gen)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:
            self._runtime.logger().exception("cursor acp stdout drain failed")
        finally:
            self._staged_images = []
            self._pending_questions.clear()
            self._pending_permissions.clear()
            if not cancelled:
                if my_gen == self._stdout_generation:
                    self._started = False
                try:
                    returncode = await asyncio.wait_for(proc.wait(), timeout=1.0)
                except Exception:
                    returncode = proc.returncode if proc.returncode is not None else -1
                stderr_task = self._stderr_task
                if stderr_task is not None:
                    try:
                        await asyncio.wait_for(stderr_task, timeout=1.0)
                    except Exception:
                        pass
                self._runtime.logger().info(
                    "cursor acp stdout closed tab=%s exit_code=%s", self.session.tab_id, returncode
                )
                self._record_process_exit_error(returncode)
            for future in self._pending_requests.values():
                if not future.done():
                    future.set_exception(
                        self._connection_closed_error("cursor acp server exited before response")
                    )
            self._pending_requests.clear()
            if not cancelled:
                prompt_task = self._prompt_task
                if prompt_task is not None and not prompt_task.done():
                    await asyncio.gather(prompt_task, return_exceptions=True)
            await self._enqueue_notification(None, generation=my_gen)

    async def _dispatch_stdout_record(
        self, record: Dict[str, Any], *, generation: Optional[int] = None
    ) -> None:
        my_gen = self._stdout_generation if generation is None else generation
        if "id" in record:
            if "method" in record:
                await self._handle_server_request(record)
            else:
                req_id = record.get("id")
                if isinstance(req_id, int):
                    future = self._pending_requests.pop(req_id, None)
                    if future is not None and not future.done():
                        future.set_result(record)
        else:
            await self._handle_notification(record, generation=my_gen)

    def maybe_capture_conversation_id(self, record: Dict[str, Any]) -> None:
        """Capture session_id for legacy stream-json records when present."""
        if self._conversation_id_verified or self._defer_initial_adoption:
            return
        if record.get("type") == "system" and record.get("subtype") == "init":
            sid = record.get("session_id")
            if isinstance(sid, str) and sid:
                self._persist_conversation_id(sid)
                self._handshake_complete = True
