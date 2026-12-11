"""Persistent stream-json transport for the Antigravity CLI (``agy``).

A Chat keeps one ``agyx --input-format stream-json --output-format stream-json``
process and submits one newline-terminated user record per turn. ``result`` ends
that turn, not the process; keeping stdin open avoids repeating CLI sign-in,
model discovery and workspace initialization. ``--conversation`` is needed only
when replacing the process after Stop, a launch-configuration change, or a
bounded in-turn transient error recovery.

``agyx`` is the existing local proxy/TLS wrapper; Hub does not manage its shared
proxy or read the CLI's credentials or private conversation database.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import tempfile
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from ....models import ChatMode, ManagedSession, StreamModeOption
from ..antigravity_events import (
    _extract_manage_subagents_changes,
    _extract_send_message_recipient,
    _extract_spawned_subagents,
    _extract_step_tool_output,
    _has_non_retryable_antigravity_error,
    _is_recovered_turn_result_error,
    _is_retryable_antigravity_error,
)
from ..base import is_substantive_answer
from . import shell_signal_guard
from .process import ProcessSession

_IDLE_EXIT_GRACE_SECONDS = 2.0
# agy reports its conversation id in the startup ``init`` record. Cold starts
# include sign-in, model discovery and workspace refresh, so allow a full
# provider startup budget without hanging the transport forever.
_ROTATION_INIT_TIMEOUT_SECONDS = 120.0
# Provider death must release the rotation wait promptly: the send holds the
# tailer's send lock, so a 120 s wait would also delay the failure notice and
# Stop handling.
_ROTATION_INIT_POLL_SECONDS = 0.1

# Bounded same-turn recovery when agy fails mid-turn on a transient upstream
# error (HTTP 404 NOT_FOUND, DEADLINE_EXCEEDED/timeout, EOF/connection reset,
# 5xx UNAVAILABLE/INTERNAL, or non-cancelled abnormal process exit).
_MAX_TURN_RECOVERY_RETRIES = 2
_TURN_RECOVERY_RETRY_DELAYS: Tuple[float, ...] = (0.5, 1.0)
_RECOVERY_CONTINUE_PROMPT = (
    "Continue from where the interrupted turn left off using the existing "
    "conversation context and completed tool outputs without repeating "
    "already completed steps."
)


class AntigravitySession(ProcessSession):
    """One serial stream-json conversation per live Chat transport."""

    adapter_id = "antigravity-native"
    schema_version = 1

    def __init__(
        self,
        session: ManagedSession,
        conversation_id_persist: Optional[Callable[[str], None]] = None,
        seed_history: Optional[str] = None,
        on_seed_consumed: Optional[Callable[[], Awaitable[Any]]] = None,
    ) -> None:
        super().__init__(
            session,
            conversation_id_persist=conversation_id_persist,
            seed_history=seed_history,
            on_seed_consumed=on_seed_consumed,
        )
        # The push consumer and the first send may both start the transport.
        self._start_lock = asyncio.Lock()
        self._launch_fingerprint: Optional[str] = None
        # A launch resumes an existing conversation only when it passes a
        # provider-issued id. A fresh process is reusable for Dot rotation.
        self._launch_resume_id: Optional[str] = None
        self._turns_on_process = 0
        self._rotation_init: Optional[asyncio.Future[str]] = None
        # A rotation captures a provider id before Dot associates it. Defer
        # the tab persistence until adoption so a rejected candidate cannot
        # become the resumable identity.
        self._defer_rotation_persist = False
        self._rotation_epoch = 0
        self._init_epoch = 0
        # Stable identity to restore when a prepared rotation is rejected.
        self._rotation_previous_id: Optional[str] = None
        self._rotation_previous_verified = False
        # While replacing a conversation for Dot rotation, an id captured by
        # the retired process must not turn the new launch into a resume.
        self._force_fresh_launch = False
        self._staged_images: List[Path] = []
        self._inflight_images: List[Path] = []
        # Same-turn transient failure recovery state.
        self._min_valid_stdout_generation = 0
        self._preserving_turn_stream = False
        self._max_turn_recovery_retries: int = _MAX_TURN_RECOVERY_RETRIES
        self._turn_recovery_retry_delays: Optional[Tuple[float, ...]] = None
        self._turn_recovery_attempts = 0
        self._turn_recovery_task: Optional[asyncio.Task[bool]] = None
        self._turn_recovery_generation: Optional[int] = None
        self._retired_reader_task: Optional[asyncio.Task[None]] = None
        self._last_recovery_error: Optional[str] = None
        self._active_turn_prompt_text: str = ""
        self._active_turn_saw_tool_step = False
        self._active_turn_result_seen = False
        self._attempt_saw_record = False
        self._attempt_saw_tool_step = False
        self._attempt_post_tool_text = ""
        self._attempt_saw_error_step = False
        self._attempt_saw_error_after_response = False
        self._attempt_last_step_error: Optional[str] = None
        self._active_subagent_ids: Set[str] = set()
        self._subagent_log_paths: Dict[str, Path] = {}
        self._waiting_for_background_tasks = False
        self._last_background_activity_at: Optional[float] = None
        self._observed_bg_file_stats: Dict[Path, Tuple[int, int]] = {}

    def _effective_retry_delays(self) -> Tuple[float, ...]:
        if self._turn_recovery_retry_delays is not None:
            return self._turn_recovery_retry_delays
        return _TURN_RECOVERY_RETRY_DELAYS

    def _reset_attempt_tracking(self) -> None:
        self._attempt_saw_record = False
        self._attempt_saw_tool_step = False
        self._attempt_post_tool_text = ""
        self._attempt_saw_error_step = False
        self._attempt_saw_error_after_response = False
        self._attempt_last_step_error = None
        self._active_subagent_ids.clear()
        self._subagent_log_paths.clear()
        self._waiting_for_background_tasks = False
        self._last_background_activity_at = None
        self._observed_bg_file_stats.clear()

    def _reset_turn_recovery_state(self, *, prompt_text: str = "") -> None:
        self._turn_recovery_attempts = 0
        self._last_recovery_error = None
        self._active_turn_prompt_text = prompt_text
        self._active_turn_saw_tool_step = False
        self._active_turn_result_seen = False
        self._reset_attempt_tracking()

    def has_pending_background_work(self) -> bool:
        """True while agy is waiting on native/Hub subagents or background tasks."""
        if not self._turn_in_flight or self._client_requested_stop:
            return False
        if self._active_subagent_ids or self._waiting_for_background_tasks:
            return True
        from ...subagent_parent_notify import has_running_hub_subagents

        tab_id = getattr(self.session, "tab_id", "") or ""
        return bool(tab_id and has_running_hub_subagents(tab_id))

    def latest_background_activity_monotonic(self) -> Optional[float]:
        """Return monotonic timestamp of latest native subagent/task progress."""
        if not self.has_pending_background_work():
            return None
        candidate_paths: List[Path] = list(self._subagent_log_paths.values())
        brain_root = Path.home() / ".gemini" / "antigravity-cli" / "brain"
        for sub_id in self._active_subagent_ids:
            if sub_id not in self._subagent_log_paths and not sub_id.startswith("subagent:"):
                candidate_paths.append(
                    brain_root / sub_id / ".system_generated" / "logs" / "transcript.jsonl"
                )
        if self._conversation_id and self._waiting_for_background_tasks:
            tasks_dir = brain_root / self._conversation_id / ".system_generated" / "tasks"
            try:
                if tasks_dir.is_dir():
                    candidate_paths.extend(tasks_dir.glob("*.log"))
            except OSError:
                pass
        progressed = False
        for path in candidate_paths:
            try:
                st = path.stat()
            except OSError:
                continue
            sig = (st.st_mtime_ns, st.st_size)
            prev = self._observed_bg_file_stats.get(path)
            if prev is None:
                self._observed_bg_file_stats[path] = sig
            elif sig != prev:
                self._observed_bg_file_stats[path] = sig
                progressed = True
        if progressed:
            self._last_background_activity_at = time.monotonic()
        return self._last_background_activity_at

    def _note_step_background_work(self, step: Dict[str, Any]) -> None:
        step_type = str(step.get("step_type") or "")
        step_index = step.get("step_index")
        idx = step_index if isinstance(step_index, int) and not isinstance(step_index, bool) else 0
        raw_info = step.get("tool_info")
        tool_info: Dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
        raw_sub = step.get("subagent_info")
        subagent_info: Dict[str, Any] = raw_sub if isinstance(raw_sub, dict) else {}
        default_name = "invoke_subagent" if step_type == "subagent" else "tool"
        tool_name = str(step.get("tool_name") or tool_info.get("name") or default_name)
        output = _extract_step_tool_output(step_type, tool_info, subagent_info)
        if output.startswith("Command failed to run"):
            return
        if step_type == "subagent" or tool_name == "invoke_subagent":
            spawned = _extract_spawned_subagents(
                tool_info=tool_info,
                subagent_info=subagent_info,
                output=output,
                step_index=idx,
            )
            for sub_id, _role, log_path in spawned:
                self._active_subagent_ids.add(sub_id)
                if log_path is not None:
                    self._subagent_log_paths[sub_id] = log_path
            self._last_background_activity_at = time.monotonic()
            return
        if tool_name == "send_message":
            recipient = _extract_send_message_recipient(tool_info, output)
            if recipient:
                self._active_subagent_ids.add(recipient)
                self._last_background_activity_at = time.monotonic()
            return
        if tool_name == "manage_subagents":
            action, target_ids, listed_states = _extract_manage_subagents_changes(tool_info, output)
            if action == "kill" or "Successfully killed" in output:
                if target_ids:
                    for cid in target_ids:
                        self._active_subagent_ids.discard(cid)
                        self._subagent_log_paths.pop(cid, None)
                else:
                    self._active_subagent_ids.clear()
                    self._subagent_log_paths.clear()
            elif listed_states:
                for cid, state_str, _role in listed_states:
                    if state_str in {"running", "active", "working"}:
                        self._active_subagent_ids.add(cid)
                        self._last_background_activity_at = time.monotonic()
                    elif state_str in {
                        "killed",
                        "cancelled",
                        "canceled",
                        "errored",
                        "failed",
                    }:
                        self._active_subagent_ids.discard(cid)
                        self._subagent_log_paths.pop(cid, None)
            return
        if tool_name == "schedule" or "running as a background task with task id:" in output:
            self._waiting_for_background_tasks = True
            self._last_background_activity_at = time.monotonic()

    def _invalidate_stdout_stream(self) -> None:
        super()._invalidate_stdout_stream()
        if not self._preserving_turn_stream or self._client_requested_stop:
            self._min_valid_stdout_generation = self._stdout_generation

    async def _terminate_process_preserving_turn_stream(self) -> None:
        self._preserving_turn_stream = True
        try:
            await self._terminate_process(reason="turn-recovery-rollover")
        finally:
            self._preserving_turn_stream = False
            if not self._turn_in_flight or self._client_requested_stop:
                self._min_valid_stdout_generation = self._stdout_generation

    async def read_line(self) -> Optional[Dict[str, Any]]:
        """Await one parsed JSON record from stdout, or ``None`` on EOF.

        During an in-turn retry, ``_stdout_generation`` advances for the
        replacement process while ``_min_valid_stdout_generation`` stays pinned
        at the turn's starting generation so already-queued ``init``,
        ``step_update``, and ``retry_status`` records from the interrupted
        attempt are still delivered in FIFO order. Cancellation, ``stop()``,
        and rotation advance ``_min_valid_stdout_generation`` to
        ``_stdout_generation`` so retired turns' records are discarded.
        """
        while True:
            generation, record = await self._stdout_queue.get()
            if record is None:
                if generation == self._stdout_generation:
                    self._client_requested_stop = False
                    return None
                continue
            if generation >= self._min_valid_stdout_generation:
                self._client_requested_stop = False
                return record

    def accepts_notification(self, record: Dict[str, Any]) -> bool:
        # The CLI runs one input line at a time and ends it with ``result``;
        # SessionCore keeps the next line gated until that result is consumed.
        # Once a turn is cancelled or stopped, late turn-interior records that
        # were already dequeued must be dropped.
        if record.get("event") in {"step_update", "result", "retry_status"}:
            return bool(self._turn_in_flight and not self._client_requested_stop)
        return True

    def _configuration_fingerprint(self, provider_env: Dict[str, str]) -> str:
        # A conversation id learned from init is not a launch-setting change.
        # Hash env values rather than keeping another copy of credentials.
        encoded = json.dumps(
            {
                "env": provider_env,
                "mode": self._current_mode,
                "solo": self.session.solo_mode,
                "cwd": self._cwd,
            },
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    async def start(self) -> None:
        recovery = self._turn_recovery_task
        if recovery is not None and not recovery.done() and recovery is not asyncio.current_task():
            try:
                await asyncio.shield(recovery)
            except (asyncio.CancelledError, Exception):
                pass
        async with self._start_lock:
            if (
                self._started
                and self._process is not None
                and self._process.returncode is None
                and self._reader_task is not None
                and not self._reader_task.done()
            ):
                return
            self._started = False
            self._handshake_complete = False
            if self._process is not None or self._reader_task is not None:
                await self._terminate_process(reason="start-relaunch")
            # Record what this launch resumes, not what init later learns: only
            # a process launched without a resumed id is a fresh conversation.
            # Compute it in the same synchronous stretch as ``_build_command``.
            provider_env = await self._build_provider_env()
            resume = self._resume_arg()
            self._launch_resume_id = resume[1] if resume else None
            self._turns_on_process = 0
            fingerprint = self._configuration_fingerprint(provider_env)
            cmd = self._build_command(provider_env)
            self._stderr_buffer = b""
            self._exit_error = None
            self._active_turn_result_seen = False
            self._reset_attempt_tracking()
            try:
                self._process = await self._spawn_subprocess(cmd, provider_env)
            except FileNotFoundError:
                self._last_error = f"provider binary not found: {cmd[0]}"
                raise
            except OSError as exc:
                self._last_error = f"failed to launch provider: {exc}"
                raise
            # The shared NDJSON reader also handles a persistent stream: its
            # generation changes on process replacement, never at turn end.
            self._min_valid_stdout_generation = self._stdout_generation
            self._reader_task = asyncio.create_task(
                self._drain_oneshot_stdout(self._stdout_generation)
            )
            self._stderr_task = asyncio.create_task(self._drain_stderr())
            self._launch_fingerprint = fingerprint
            self._last_error = None
            self._started = True
            # agy has no independent RPC handshake. It may emit init only
            # after input, so writable stdin is sufficient for send readiness.
            self._handshake_complete = True
            if not self._conversation_id_verified:
                self._hub_runtime_guidance_injected = False
            self._runtime.logger().info(
                "Antigravity CLI started for session %s (pid=%s)",
                self.session.id,
                self._process.pid,
            )

    async def _cancel_turn_recovery(self) -> None:
        task = self._turn_recovery_task
        current = asyncio.current_task()
        if task is not None and task is not current:
            self._turn_recovery_task = None
            self._turn_recovery_generation = None
            if not task.done():
                task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        retired = self._retired_reader_task
        if retired is not None and retired is not current:
            self._retired_reader_task = None
            if not retired.done():
                retired.cancel()
            try:
                await retired
            except (asyncio.CancelledError, Exception):
                pass

    async def stop(self) -> None:
        await self._cancel_turn_recovery()
        async with self._start_lock:
            await self._cancel_turn_recovery()
            self._started = False
            self._handshake_complete = False
            self._launch_fingerprint = None
            process = self._process
            try:
                if (
                    not self.turn_in_flight
                    and process is not None
                    and process.returncode is None
                    and process.stdin is not None
                ):
                    # Retire before EOF so the consumer cannot treat this
                    # intentional idle shutdown as a provider crash.
                    self._invalidate_stdout_stream()
                    try:
                        process.stdin.close()
                        await asyncio.wait_for(process.wait(), timeout=_IDLE_EXIT_GRACE_SECONDS)
                    except (asyncio.TimeoutError, OSError):
                        pass
            finally:
                self._clear_staged_images()
                # Active cancellation skips EOF (which would wait for the
                # turn). The shared teardown also reaps surviving children
                # after a graceful exit or an expired idle grace period.
                await super().stop()

    def _end_turn(self) -> None:
        inflight = self._inflight_images
        self._inflight_images = []
        self._cleanup_images(inflight)
        self._active_turn_prompt_text = ""
        self._active_turn_saw_tool_step = False
        self._turn_recovery_attempts = 0
        self._last_recovery_error = None
        self._reset_attempt_tracking()
        super()._end_turn()

    async def _drain_stderr(self) -> None:
        """Bounded stderr capture plus agy background-task wait notice detection."""
        proc = self._process
        if proc is None or proc.stderr is None:
            return
        marker = b"root agent idle; waiting"
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                window = self._stderr_buffer[-(len(marker) - 1) :] + chunk
                self._stderr_buffer = (self._stderr_buffer + chunk)[
                    -self._runtime.stderr_buffer_max() :
                ]
                if marker in window:
                    self._waiting_for_background_tasks = True
                    self._last_background_activity_at = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception:
            self._runtime.logger().exception("native transport stderr drain failed")

    async def _prepare_for_send(self) -> None:
        if self.turn_in_flight:
            return
        await self.start()
        provider_env = await self._build_provider_env()
        if self._configuration_fingerprint(provider_env) != self._launch_fingerprint:
            # Model/mode/permissions are process flags; stream-json does not
            # support runtime control messages. Resume only between turns.
            self._runtime.logger().info(
                "Restarting Antigravity CLI after launch configuration changed for session %s",
                self.session.id,
            )
            await self.restart_for_recovery()

    async def cancel_active_turn(self) -> None:
        if self.turn_in_flight or self._turn_recovery_task is not None:
            self._client_requested_stop = True
            self._min_valid_stdout_generation = self._stdout_generation
            await self._cancel_turn_recovery()
            # Closing stdin waits for the current turn rather than cancelling
            # it. Reuse the shared bounded process-group teardown and resume.
            await self.restart_for_recovery()

    def available_modes(self) -> List[StreamModeOption]:
        # The probe takes the binary name (agyx), not the provider id.
        if self._runtime.help_confirms_plan_mode("agyx", "--mode"):
            return [self._runtime.default_mode(), self._runtime.plan_mode()]
        return [self._runtime.default_mode()]

    def _resume_arg(self) -> List[str]:
        """agy's ``--conversation <id>`` only accepts an id the CLI itself
        issued (captured from ``init``); never pass an unverified id."""
        if self._force_fresh_launch:
            return []
        sid = self._conversation_id
        if sid and self._conversation_id_verified:
            return ["--conversation", sid]
        return []

    async def rotate_conversation(self) -> str:
        """Start a fresh provider conversation and return its verified id.

        agy issues ids only in its startup ``init`` record, so a rotation uses
        the fresh process already launched for this turn when it has served no
        turn, otherwise replaces a resumed/used process and waits for its init.
        Waiting happens now, before the prompt is written, so Dot can associate
        a real provider id instead of inventing a non-resumable one.
        """
        if not self._defer_rotation_persist:
            # Keep the stable identity across an abandoned rotation so a
            # rejected candidate can be discarded without losing the old one.
            self._rotation_previous_id = self._conversation_id
            self._rotation_previous_verified = self._conversation_id_verified
        self._rotation_epoch += 1
        if not self._has_unused_fresh_process():
            await self._replace_process_for_rotation()
            # The consumer may have started the replacement and captured its
            # init while this task was replacing the process.
            accept_cached = self._init_epoch == self._rotation_epoch
            return await self._await_rotation_conversation_id(accept_cached=accept_cached)
        self._defer_rotation_persist = True
        return await self._await_rotation_conversation_id()

    def adopt_rotated_conversation(self, conversation_id: str) -> None:
        # ``init`` already verified this provider-issued id; commit it as the
        # resumable identity only now that Dot accepted the association.
        if not self._conversation_id_verified or self._conversation_id != conversation_id:
            raise RuntimeError(f"{self.adapter_id} has no matching prepared rotation")
        self._adopt_rotated_conversation_id(conversation_id)
        self._defer_rotation_persist = False
        self._rotation_previous_id = None
        self._rotation_previous_verified = False

    async def discard_rotated_conversation(self, conversation_id: str) -> None:
        # Dot rejected the candidate: retire its process and restore the
        # previous identity instead of making the candidate resumable.
        if not self._defer_rotation_persist or self._conversation_id != conversation_id:
            return
        await self._abort_rotation_process()
        self._restore_rotation_identity()

    def _restore_rotation_identity(self) -> None:
        self._conversation_id = self._rotation_previous_id
        self._conversation_id_verified = self._rotation_previous_verified
        self._force_fresh_launch = False
        self._rotation_previous_id = None
        self._rotation_previous_verified = False
        if self._conversation_id and self._conversation_id_verified:
            self._persist_conversation_id(self._conversation_id, force=True)

    def _has_unused_fresh_process(self) -> bool:
        return (
            self._started
            and self._process is not None
            and self._process.returncode is None
            and self._reader_task is not None
            and not self._reader_task.done()
            and self._launch_resume_id is None
            and self._turns_on_process == 0
        )

    async def _replace_process_for_rotation(self) -> None:
        # ``_terminate_process`` (unlike ``stop``) does not end the turn that is
        # already in flight; staged images belong to that turn and stay.
        await self._abort_rotation_process()
        # Set after abort (which clears it) and before start, so the
        # replacement's init is deferred until Dot adopts the candidate.
        self._defer_rotation_persist = True
        await self.start()

    async def _abort_rotation_process(self) -> None:
        # Serialize with start(): the consumer may notice ``_started`` drop and
        # launch a replacement while this teardown is in flight.
        await self._cancel_turn_recovery()
        async with self._start_lock:
            self._started = False
            self._handshake_complete = False
            self._launch_fingerprint = None
            # This teardown is deliberate: an EOF observed by the consumer is
            # a replacement, not a fatal provider death.
            self._client_requested_stop = True
            self._force_fresh_launch = True
            self._defer_rotation_persist = False
            self._conversation_id = None
            self._conversation_id_verified = False
            self._launch_resume_id = None
            self._turns_on_process = 0
            await self._terminate_process(reason="conversation-rotation")
            # A record dispatched from the retired process must not reinstate
            # its conversation id before the fresh launch reads it.
            self._conversation_id = None
            self._conversation_id_verified = False

    async def _await_rotation_conversation_id(self, *, accept_cached: bool = True) -> str:
        if accept_cached and self._conversation_id and self._conversation_id_verified:
            self._force_fresh_launch = False
            return self._conversation_id
        loop = asyncio.get_running_loop()
        ready: asyncio.Future[str] = loop.create_future()
        self._rotation_init = ready
        deadline = loop.time() + _ROTATION_INIT_TIMEOUT_SECONDS
        try:
            # ``init`` may have been captured between the check and the future.
            if accept_cached and self._conversation_id and self._conversation_id_verified:
                self._force_fresh_launch = False
                return self._conversation_id
            while not ready.done():
                if not self._rotation_process_alive():
                    detail = (
                        self._exit_error
                        or "Antigravity CLI exited before reporting a conversation id"
                    )
                    # Retire the dead process's EOF so the consumer does not
                    # additionally mark the whole session hard-failed; the
                    # next send/consumer start begins from a clean process.
                    await self._abort_rotation_process()
                    self._restore_rotation_identity()
                    raise RuntimeError(detail)
                remaining = deadline - loop.time()
                if remaining <= 0:
                    await self._abort_rotation_process()
                    self._restore_rotation_identity()
                    raise RuntimeError("Antigravity CLI did not report a conversation id") from None
                await asyncio.wait({ready}, timeout=min(_ROTATION_INIT_POLL_SECONDS, remaining))
            return ready.result()
        finally:
            if self._rotation_init is ready:
                self._rotation_init = None

    def _rotation_process_alive(self) -> bool:
        process = self._process
        return (
            self._started
            and process is not None
            and process.returncode is None
            and self._reader_task is not None
            and not self._reader_task.done()
        )

    def _build_command(self, provider_env: Optional[Dict[str, str]] = None) -> List[str]:
        is_plan = self._current_mode == ChatMode.PLAN.value
        cmd = [
            "agyx",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
        ]
        # Slash-command expansion is irrelevant to headless Hub turns, but agy
        # explicitly makes ``--mode plan`` a no-op when it is disabled (it
        # warns and runs unrestricted), so only suppress it outside plan mode.
        if not is_plan:
            cmd.append("--disable-slash-commands")
        if self.session.solo_mode and not is_plan:
            cmd.append("--dangerously-skip-permissions")
        if is_plan:
            cmd.extend(["--mode", "plan"])
        if provider_env:
            model = provider_env.get("ANTIGRAVITY_MODEL", "").strip()
            if model:
                cmd.extend(["--model", model])
        cmd.extend(self._resume_arg())
        return cmd

    def _build_stdin(self, text: str) -> str:
        return json.dumps({"event": "user", "message": {"content": text}})

    async def _build_provider_env(self) -> Dict[str, str]:
        """Skip Hub's direct/proxy route selection.

        agyx owns the network path itself (it starts the local eligibility
        bypass proxy that chains to the deployment egress and pins
        SSL_CERT_FILE), so the generic endpoint resolver — which only knows
        claude/codex/cursor/maso — must not reject the provider. Session env
        overrides (e.g. ANTIGRAVITY_MODEL) still apply via ``_build_env``.

        The tool-shell signal guard is installed further down, in
        ``ProcessSession._spawn_subprocess``: this override replaces the base env
        builder, and adding the guard here would also change
        ``_configuration_fingerprint`` (which hashes this env) on every backend
        restart because it carries Hub's pid.
        """
        return self._build_env()

    async def _send_text(self, text: str) -> None:
        try:
            await self._cancel_turn_recovery()
            await self.start()
            self.check_delivery_admission()
            process = self._process
            if process is None or process.stdin is None:
                raise RuntimeError("Antigravity CLI stdin is unavailable")
            image_paths = self._staged_images
            self._staged_images = []
            if image_paths:
                text = self._runtime.wrap_image_guidance(text, image_paths)
            self._inflight_images = image_paths
            if self._turns_on_process:
                self._stderr_buffer = b""
                self._exit_error = None
            self._reset_turn_recovery_state(prompt_text=text)
            self._min_valid_stdout_generation = self._stdout_generation
            try:
                # EOF is reserved for shutdown; each complete NDJSON line starts
                # one turn in the already initialized CLI conversation.
                process.stdin.write((self._build_stdin(text) + "\n").encode("utf-8"))
                await process.stdin.drain()
                self._turns_on_process += 1
            except OSError as exc:
                # Delivery may have begun. Do not resend implicitly, and retire
                # the stream so a partial submission cannot leak into a retry.
                self._client_requested_stop = True
                await self.stop()
                self._last_error = "Antigravity CLI stdin closed while sending a message"
                raise RuntimeError(self._last_error) from exc
        except asyncio.CancelledError:
            self._clear_staged_images()
            self._end_turn()
            raise

    def _should_retry_result(self, result: Dict[str, Any]) -> Optional[str]:
        """Return the transient error reason if ``result`` should be retried in-turn."""
        if not self._turn_in_flight or self._client_requested_stop:
            return None
        status_value = str(result.get("status", "")).upper()
        if status_value != "ERROR":
            return None
        response = result.get("response")
        response_text = response if isinstance(response, str) else ""
        denied = result.get("denied_actions")
        headless_denied = bool(
            isinstance(denied, list)
            and any(
                isinstance(item, dict) and (item.get("display_name") or item.get("action"))
                for item in denied
            )
            and not response_text.strip()
        )
        if headless_denied:
            return None
        has_substantive_final_reply = is_substantive_answer(
            self._attempt_post_tool_text
            if self._attempt_saw_tool_step
            else (self._attempt_post_tool_text or response_text)
        )
        raw_error = result.get("error")
        error_text = raw_error.strip() if isinstance(raw_error, str) else ""
        if _is_recovered_turn_result_error(
            error_text,
            has_substantive_final_reply=has_substantive_final_reply,
            saw_error_step=self._attempt_saw_error_step,
            saw_error_after_response=self._attempt_saw_error_after_response,
        ):
            return None
        reason = error_text or (self._attempt_last_step_error or "").strip()
        if not _is_retryable_antigravity_error(reason):
            return None
        self._last_recovery_error = reason
        if self._turn_recovery_attempts >= self._max_turn_recovery_retries:
            return None
        return reason

    async def _handle_drained_record(self, generation: int, record: Dict[str, Any]) -> bool:
        """Inspect one stdout record; return True if in-turn recovery replaced this stream."""
        if generation != self._stdout_generation:
            return True
        self._attempt_saw_record = True
        kind = record.get("event")
        if kind == "init":
            self.maybe_capture_conversation_id(record)
            await self._stdout_queue.put((generation, record))
            return False
        if kind == "step_update":
            self._waiting_for_background_tasks = False
            step = record.get("step_update")
            if isinstance(step, dict):
                step_type = step.get("step_type")
                state = step.get("state")
                if step_type in {"tool", "subagent"} and state in {"ACTIVE", "DONE"}:
                    self._active_turn_saw_tool_step = True
                    self._attempt_saw_tool_step = True
                    self._attempt_post_tool_text = ""
                    self._attempt_saw_error_after_response = False
                    if state == "DONE":
                        self._note_step_background_work(step)
                elif step_type == "agent_response":
                    text = step.get("text_delta")
                    if isinstance(text, str) and text:
                        self._attempt_post_tool_text += text
                        if is_substantive_answer(self._attempt_post_tool_text):
                            self._attempt_saw_error_after_response = False
                elif step_type == "error_message" or state == "ERROR":
                    self._attempt_saw_error_step = True
                    self._attempt_saw_error_after_response = True
                    raw_err = step.get("error") or step.get("message")
                    if isinstance(raw_err, str) and raw_err.strip():
                        self._attempt_last_step_error = raw_err.strip()
            await self._stdout_queue.put((generation, record))
            return False
        if kind == "result":
            self._waiting_for_background_tasks = False
            self._active_subagent_ids.clear()
            raw_result = record.get("result")
            result_dict: Dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
            conv_id = result_dict.get("conversation_id")
            if isinstance(conv_id, str) and conv_id and not self._defer_rotation_persist:
                self._persist_conversation_id(conv_id)
            retry_reason = self._should_retry_result(result_dict)
            if retry_reason is not None:
                if await self.recover_active_turn(
                    expected_generation=generation,
                    reason=retry_reason,
                    result_record=record,
                ):
                    return True
                if self._stdout_generation != generation:
                    return True
            self._active_turn_result_seen = True
            await self._stdout_queue.put((generation, record))
            return False
        await self._stdout_queue.put((generation, record))
        return False

    async def recover_active_turn_after_inactivity(
        self,
        *,
        reason: str = "stream idle timeout (no output from Antigravity CLI)",
    ) -> bool:
        """Start bounded in-turn recovery when the active stream goes silent."""
        if not self._turn_in_flight or self._client_requested_stop or self._active_turn_result_seen:
            return False
        existing = self._turn_recovery_task
        if existing is not None and not existing.done():
            return True
        stderr_text = self._runtime.redact_diagnostic(
            self._stderr_buffer.decode("utf-8", errors="ignore").strip()
        )
        step_err = (self._attempt_last_step_error or "").strip()
        if _has_non_retryable_antigravity_error(
            stderr_text
        ) or _has_non_retryable_antigravity_error(step_err):
            return False
        if self._turn_recovery_attempts >= self._max_turn_recovery_retries:
            if step_err or stderr_text or not self._last_recovery_error:
                self._last_recovery_error = step_err or reason
            return False
        effective_reason = (
            step_err if (step_err and _is_retryable_antigravity_error(step_err)) else reason
        )
        self._last_recovery_error = effective_reason
        expected_generation = self._stdout_generation
        self._turn_recovery_generation = expected_generation
        task = asyncio.create_task(
            self._run_turn_recovery(
                expected_generation=expected_generation,
                reason=effective_reason,
                result_record=None,
            )
        )
        self._turn_recovery_task = task

        def _clear_task(done_task: asyncio.Task[bool]) -> None:
            if self._turn_recovery_task is done_task:
                self._turn_recovery_task = None
                self._turn_recovery_generation = None

        task.add_done_callback(_clear_task)
        # Yield once so the recovery task enqueues retry_status and begins
        # retiring the hung process before the caller releases _send_lock.
        await asyncio.sleep(0)
        if task.done():
            try:
                return bool(task.result())
            except (asyncio.CancelledError, Exception):
                return False
        return True

    async def _maybe_recover_after_eof(
        self,
        *,
        expected_generation: int,
        returncode: int,
        stderr_text: str,
    ) -> bool:
        if (
            not self._turn_in_flight
            or self._client_requested_stop
            or self._active_turn_result_seen
            or self._stdout_generation != expected_generation
        ):
            return False
        stderr_clean = stderr_text.strip()
        step_err = (self._attempt_last_step_error or "").strip()
        if _has_non_retryable_antigravity_error(
            stderr_clean
        ) or _has_non_retryable_antigravity_error(step_err):
            return False
        reason: Optional[str] = None
        if step_err and _is_retryable_antigravity_error(step_err):
            reason = step_err
        elif stderr_clean and _is_retryable_antigravity_error(stderr_clean):
            reason = self._exit_error or stderr_clean
        elif returncode not in (None, 0):
            reason = self._exit_error or f"provider exited with code {returncode}"
        elif self._attempt_saw_record:
            reason = step_err or self._exit_error or "stream closed unexpectedly (EOF)"
        if reason is None:
            return False
        if self._turn_recovery_attempts >= self._max_turn_recovery_retries:
            if step_err or stderr_clean or not self._last_recovery_error:
                self._last_recovery_error = reason
            return False
        self._last_recovery_error = reason
        return await self.recover_active_turn(
            expected_generation=expected_generation,
            reason=reason,
            result_record=None,
        )

    async def recover_active_turn(
        self,
        *,
        expected_generation: int,
        reason: str,
        result_record: Optional[Dict[str, Any]] = None,
    ) -> bool:
        existing = self._turn_recovery_task
        current = asyncio.current_task()
        if (
            existing is not None
            and not existing.done()
            and existing is not current
            and expected_generation == self._turn_recovery_generation
        ):
            try:
                return await asyncio.shield(existing)
            except (asyncio.CancelledError, Exception):
                return False
        if (
            not self._turn_in_flight
            or self._client_requested_stop
            or self._active_turn_result_seen
            or self._stdout_generation != expected_generation
            or self._turn_recovery_attempts >= self._max_turn_recovery_retries
        ):
            return False
        self._turn_recovery_generation = expected_generation
        task = asyncio.create_task(
            self._run_turn_recovery(
                expected_generation=expected_generation,
                reason=reason,
                result_record=result_record,
            )
        )
        self._turn_recovery_task = task
        try:
            return await asyncio.shield(task)
        except (asyncio.CancelledError, Exception):
            return False
        finally:
            if self._turn_recovery_task is task and task.done():
                self._turn_recovery_task = None
                self._turn_recovery_generation = None

    async def _run_turn_recovery(
        self,
        *,
        expected_generation: int,
        reason: str,
        result_record: Optional[Dict[str, Any]] = None,
    ) -> bool:
        if (
            not self._turn_in_flight
            or self._client_requested_stop
            or self._active_turn_result_seen
            or self._stdout_generation != expected_generation
            or self._turn_recovery_attempts >= self._max_turn_recovery_retries
        ):
            return False

        self._turn_recovery_attempts += 1
        attempt = self._turn_recovery_attempts
        max_attempts = self._max_turn_recovery_retries
        delays = self._effective_retry_delays()
        delay = float(delays[min(attempt - 1, len(delays) - 1)]) if delays else 0.0
        resumed = bool(self._conversation_id and self._conversation_id_verified)
        use_continuation = bool(resumed and self._active_turn_saw_tool_step)
        redacted_reason = self._runtime.redact_diagnostic(reason)

        retry_payload: Dict[str, Any] = {
            "state": "retrying",
            "attempt": attempt,
            "max_attempts": max_attempts,
            "delay_seconds": delay,
            "error": redacted_reason,
            "resumed": resumed,
            "continuation": use_continuation,
        }
        if self._conversation_id and self._conversation_id_verified:
            retry_payload["conversation_id"] = self._conversation_id
        if isinstance(result_record, dict):
            res_obj = result_record.get("result")
            if isinstance(res_obj, dict) and isinstance(res_obj.get("usage"), dict):
                retry_payload["usage"] = res_obj["usage"]
                if isinstance(res_obj.get("num_turns"), int):
                    retry_payload["num_turns"] = res_obj["num_turns"]

        await self._stdout_queue.put(
            (expected_generation, {"event": "retry_status", "retry": retry_payload})
        )
        self._runtime.logger().warning(
            "Antigravity transient failure on session %s (attempt %d/%d, resumed=%s, continuation=%s): %s",
            self.session.id,
            attempt,
            max_attempts,
            resumed,
            use_continuation,
            redacted_reason,
        )

        owned_generation = expected_generation
        recovered = False
        cancelled = False
        recovery_error: Optional[str] = None
        try:
            if self._reader_task is not None and self._stdout_generation == expected_generation:
                self._retired_reader_task = self._reader_task
                self._reader_task = None
            await self._terminate_process_preserving_turn_stream()
            owned_generation = self._stdout_generation

            if delay > 0:
                await asyncio.sleep(delay)

            if (
                not self._turn_in_flight
                or self._client_requested_stop
                or self._stdout_generation != owned_generation
            ):
                return False

            async with self._start_lock:
                if (
                    not self._turn_in_flight
                    or self._client_requested_stop
                    or self._stdout_generation != owned_generation
                ):
                    return False
                self.check_delivery_admission()
                provider_env = await self._build_provider_env()
                if (
                    not self._turn_in_flight
                    or self._client_requested_stop
                    or self._stdout_generation != owned_generation
                ):
                    return False
                resume = self._resume_arg()
                self._launch_resume_id = resume[1] if resume else None
                self._turns_on_process = 0
                fingerprint = self._configuration_fingerprint(provider_env)
                cmd = self._build_command(provider_env)
                self._stderr_buffer = b""
                self._exit_error = None
                self._reset_attempt_tracking()
                proc = await self._spawn_subprocess(cmd, provider_env)
                if (
                    not self._turn_in_flight
                    or self._client_requested_stop
                    or self._stdout_generation != owned_generation
                ):
                    self._last_teardown_reason = "turn-recovery-rollover"
                    await self._terminate_subprocess(proc, self._process_group)
                    self._process_group = 0
                    return False
                self._process = proc
                self._reader_task = asyncio.create_task(
                    self._drain_oneshot_stdout(owned_generation)
                )
                self._stderr_task = asyncio.create_task(self._drain_stderr())
                self._launch_fingerprint = fingerprint
                self._last_error = None
                self._started = True
                self._handshake_complete = True

                prompt_to_send = (
                    _RECOVERY_CONTINUE_PROMPT
                    if (
                        self._conversation_id
                        and self._conversation_id_verified
                        and self._active_turn_saw_tool_step
                    )
                    else self._active_turn_prompt_text
                )
                if proc.stdin is None:
                    raise RuntimeError("Antigravity CLI stdin is unavailable")
                proc.stdin.write((self._build_stdin(prompt_to_send) + "\n").encode("utf-8"))
                await proc.stdin.drain()
                self._turns_on_process += 1
                recovered = True
                return True
        except asyncio.CancelledError:
            cancelled = True
            self._launch_fingerprint = None
            if self._process is not None and self._stdout_generation == owned_generation:
                await self._terminate_process(reason="turn-recovery-abort")
            return False
        except Exception as exc:
            self._launch_fingerprint = None
            detail = self._runtime.redact_diagnostic(str(exc).strip())
            recovery_error = (
                f"Antigravity turn recovery failed: {detail}"
                if detail
                else "Antigravity turn recovery failed"
            )
            if self._last_recovery_error:
                recovery_error = f"{self._last_recovery_error} ({recovery_error})"
            self._exit_error = recovery_error
            if self._process is not None and self._stdout_generation == owned_generation:
                await self._terminate_process_preserving_turn_stream()
                owned_generation = self._stdout_generation
            return False
        finally:
            self._retired_reader_task = None
            if (
                not recovered
                and not cancelled
                and self._turn_in_flight
                and not self._client_requested_stop
                and self._stdout_generation == owned_generation
                and self._reader_task is None
                and self._process is None
            ):
                if result_record is not None:
                    self._active_turn_result_seen = True
                    await self._stdout_queue.put((owned_generation, result_record))
                else:
                    self._exit_error = (
                        recovery_error
                        or self._last_recovery_error
                        or self._exit_error
                        or "Antigravity turn recovery failed"
                    )
                    await self._stdout_queue.put((owned_generation, None))

    async def _drain_oneshot_stdout(self, generation: int) -> None:
        proc = self._process
        if proc is None or proc.stdout is None:
            return
        cancelled = False
        buffer = b""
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
                    if isinstance(record, dict):
                        if await self._handle_drained_record(generation, record):
                            return
            if buffer:
                text = buffer.decode("utf-8", errors="ignore").strip()
                if text:
                    try:
                        record = json.loads(text)
                    except json.JSONDecodeError:
                        record = None
                    if isinstance(record, dict):
                        if await self._handle_drained_record(generation, record):
                            return
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:
            self._runtime.logger().exception("native transport stdout drain failed")
        finally:
            if cancelled:
                await self._stdout_queue.put((generation, None))
                return
            if generation != self._stdout_generation:
                return
            try:
                returncode = await proc.wait()
            except Exception:
                returncode = -1
            stderr_task = self._stderr_task
            if stderr_task is not None:
                try:
                    await stderr_task
                except Exception:
                    pass
            stderr_text = self._runtime.redact_diagnostic(
                self._stderr_buffer.decode("utf-8", errors="ignore").strip()
            )
            if returncode != 0:
                self._exit_error = self._describe_returncode(returncode) + (
                    f": {stderr_text}" if stderr_text else ""
                )
                if (
                    returncode < 0
                    and self._last_teardown_reason is None
                    and generation == self._stdout_generation
                ):
                    self._explain_unrequested_signal_death(returncode, generation)
            if self._active_turn_result_seen:
                # A terminal result record was already queued for this turn.
                # agy 1.5.27 exits the process after emitting a turn error
                # result; do not enqueue a trailing EOF sentinel that would
                # hard-fail the session or synthesize a duplicate completion.
                return
            if await self._maybe_recover_after_eof(
                expected_generation=generation,
                returncode=returncode,
                stderr_text=stderr_text,
            ):
                return
            if self._stdout_generation != generation:
                return
            if self._exit_error is None and self._last_recovery_error:
                self._exit_error = self._last_recovery_error
            elif (
                self._exit_error is not None
                and self._last_recovery_error
                and not stderr_text
                and self._last_recovery_error not in self._exit_error
            ):
                self._exit_error = f"{self._exit_error} ({self._last_recovery_error})"
            await self._stdout_queue.put((generation, None))

    def _explain_unrequested_signal_death(self, returncode: int, generation: int) -> None:
        """Annotate a provider death by a signal Hub never sent.

        The CLI runs each tool command as ``bash -c`` in a *direct* child, so a
        command that signals its parent process (``psutil``'s
        ``parent().send_signal(SIGTERM)`` in a failing worker, for example)
        kills the resident CLI and drops the turn. Hub cannot recall that
        signal, but it can report what happened: the turn failure names the
        signal and its likely origin instead of an anonymous non-zero exit, and
        the log records whether the tool-shell guard was in place for the
        process that died.

        The wording depends on whether the guard was in place, because the guard
        changes which origins are plausible -- never on a claim about who sent
        the signal. Everything here is phrased as a likely origin, never as
        fact: Hub sees the exit status, not the sender.
        """

        try:
            name = signal.Signals(-returncode).name
        except ValueError:  # pragma: no cover - unreachable for real signals
            name = f"signal {-returncode}"
        upward = -returncode in shell_signal_guard.GUARDED_SIGNALS
        guarded = self._shell_signal_guard_active
        if upward and guarded:
            # The guard absorbs this signal when it comes from a command's own
            # bash tool shell, so that route is the *less* likely one here.
            origin = (
                "the tool-shell guard was installed for this process and absorbs this signal when "
                "a command's own bash tool shell sends it, so a command that bypassed the guard "
                "(another shell, a service the CLI started, a direct pid target) or an external "
                "sender is the likelier origin"
            )
        elif upward:
            origin = (
                "the tool-shell guard was not installed for this process, so a command the CLI "
                "started (a tool shell included) is a plausible origin"
            )
        else:
            origin = (
                "the guard cannot intercept this signal, so a command that targets the CLI "
                "directly, an external kill, the OOM killer or a CLI crash could all have caused it"
            )
        detail = f" -- {name} was not sent by Hub; {origin}"
        self._runtime.logger().warning(
            "Antigravity CLI was killed by unrequested %s "
            "(session=%s tab=%s pid=%s generation=%s guard=%s upward=%s)",
            name,
            self.session.id,
            getattr(self.session, "tab_id", None),
            getattr(self._process, "pid", None),
            generation,
            "enabled" if guarded else "disabled",
            upward,
        )
        self._exit_error = (self._exit_error or self._describe_returncode(returncode)) + detail

    def _stage_images(self, images: List[bytes]) -> None:
        """Stage images to temp files referenced by path in the next prompt.

        Antigravity's stream-json user message carries a string ``content``
        field, so attached images are staged inside the app-owned 0700 image
        temp directory and referenced by absolute path in a sentinel-wrapped
        prompt block for the CLI's multimodal ``read_file`` tool. Temp files
        are deleted when the turn ends (completion, cancellation, or error)
        and on ``stop``.
        """
        if not images:
            return
        temp_dir = self._runtime.cursor_image_temp_dir()
        for img in images:
            media_type = self._runtime.detect_image_mime(img)
            if media_type is None:
                raise ValueError("unsupported image format or not an image")
            fd, path = tempfile.mkstemp(
                prefix="agy-img-",
                suffix=self._runtime.mime_extension(media_type),
                dir=str(temp_dir),
            )
            f = None
            try:
                f = os.fdopen(fd, "wb")
                f.write(img)
                f.flush()
            except Exception:
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            finally:
                if f is not None:
                    try:
                        f.close()
                    except OSError:
                        pass
                else:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            self._staged_images.append(Path(path))

    def _clear_staged_images(self) -> None:
        staged = self._staged_images
        self._staged_images = []
        self._cleanup_images(staged)

    @staticmethod
    def _cleanup_images(paths: List[Path]) -> None:
        for p in paths:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def maybe_capture_conversation_id(self, record: Dict[str, Any]) -> None:
        """Capture the conversation id from agy's ``init`` record."""
        if record.get("event") != "init":
            return
        sid = record.get("conversation_id")
        if isinstance(sid, str) and sid:
            if self._defer_rotation_persist:
                # Dot must associate and adopt this candidate before it becomes
                # the tab's resumable identity.
                self._conversation_id = sid
                self._conversation_id_verified = True
            else:
                self._persist_conversation_id(sid)
            self._handshake_complete = True
            self._init_epoch = self._rotation_epoch
            # This process now has a valid id, so later launches may resume it.
            self._force_fresh_launch = False
            ready = self._rotation_init
            if ready is not None and not ready.done():
                ready.set_result(sid)
