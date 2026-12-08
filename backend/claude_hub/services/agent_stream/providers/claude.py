"""ClaudeSession implementation; compatibility dependencies are explicit."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

from ....models import ChatMode, ManagedSession, StreamModeOption
from ..provider_network import ProviderEndpointUnknownError, ProviderNetworkError
from .process import ProcessSession

# Tiered idle reaping threshold for persistent Claude stream-json processes.
# An idle process (no turn in flight) is released after this window so inactive
# Chat tabs do not hold CLI memory indefinitely; the next user turn seamlessly
# respawns with ``--resume <conversation_id>``.
_CLAUDE_IDLE_PROCESS_TTL_S = 240.0


class ClaudeSession(ProcessSession):
    """Claude Code native transport via persistent bidirectional ``stream-json``.

    Spawns ``claude --print --verbose --input-format stream-json
    --output-format stream-json --include-partial-messages`` and keeps its
    stdin open across turns so subsequent user turns and in-turn steering
    messages are written directly as ``SDKUserMessage`` JSONL lines without
    cold-spawning a new CLI process per turn.

    When idle past ``idle_process_ttl_s`` (default 4 minutes), the persistent
    process is automatically released and the next turn seamlessly respawns
    with ``--resume``. If the process exits unexpectedly (EOF on stdout), the
    next turn transparently rebuilds it with ``--resume`` while isolating
    turn completion via ``user_message_uuid``.

    Images are sent as ``image`` content blocks inside the user message
    envelope (``source.type=base64``).
    """

    adapter_id = "claude-native"
    schema_version = 1
    idle_process_ttl_s: float = _CLAUDE_IDLE_PROCESS_TTL_S
    # Capability flags (tool timeline, SDKUserMessage base64 images, native
    # system instructions, active steering, exact goal usage) come from the
    # ProviderSpec registry via SessionCore property defaults.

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
        # Staged image bytes for the next turn's user message content blocks.
        self._staged_images: List[bytes] = []
        self._network_settings_by_gen: Dict[int, Path] = {}
        self._validated_tab_settings_payload: Optional[Dict[str, Any]] = None
        self._validated_claude_launch_env: Optional[Dict[str, str]] = None
        self._tab_endpoint_is_authoritative = False
        self._input_message_uuid: Optional[str] = None
        # Earlier user_message_uuids sent in the same active turn before an
        # in-turn steer; intermediate result records for superseded messages
        # must not prematurely close the steered turn.
        self._superseded_input_uuids: set[str] = set()
        self._launch_fingerprint: Optional[Tuple[Any, ...]] = None
        self._idle_since: Optional[float] = None
        self._idle_reap_task: Optional[asyncio.Task[None]] = None
        self._idle_reaping: bool = False
        self._persistent_eof_seen: bool = False
        self._persistent_stream_initialized: bool = False
        self._active_stdin_payload: Optional[str] = None
        self._active_turn_has_side_effect_or_output: bool = False
        self._active_turn_result_seen: bool = False
        self._active_turn_eof_recovered: bool = False
        self._eof_recovery_task: Optional[asyncio.Task[bool]] = None
        self._eof_recovery_generation: Optional[int] = None
        self._eof_recovery_replayed_uuid: Optional[str] = None
        self._claude_user_msgs_before_turn: Optional[int] = None
        self._active_turn_steered_in_place: bool = False
        self._persisted_input_uuids: set[str] = set()
        self._last_cancelled_persisted_uuids: set[str] = set()

    def accepts_notification(self, record: Dict[str, Any]) -> bool:
        """Only the latest submitted input's result may release its turn guard.

        A resumed or persistent Claude process can emit background-task results
        before it answers stdin, including empty zero-turn results for batched
        notices, or an intermediate result for a pre-steer user message.
        Admitting those would retire the turn guard and discard the real
        answer. Prefer explicit ``user_message_uuid`` correlation; older CLIs
        may only give provenance. Unattributed legacy results and legitimate
        zero-turn commands still end their turn unless a newer steer is waiting.
        """
        rtype = record.get("type")
        if rtype == "assistant":
            self._active_turn_has_side_effect_or_output = True
        elif rtype == "stream_event":
            ev = record.get("event")
            if isinstance(ev, dict) and ev.get("type") in {
                "content_block_start",
                "content_block_delta",
                "content_block_stop",
                "message_stop",
            }:
                self._active_turn_has_side_effect_or_output = True
        if rtype != "result" or self._input_message_uuid is None:
            if rtype == "result":
                self._active_turn_result_seen = True
            return True
        linked: set[str] = set()
        singular = record.get("user_message_uuid")
        if isinstance(singular, str) and singular:
            linked.add(singular)
        plural = record.get("user_message_uuids")
        if isinstance(plural, list):
            linked.update(value for value in plural if isinstance(value, str) and value)
        if linked:
            accepted = self._input_message_uuid in linked
            if accepted:
                self._active_turn_result_seen = True
            return accepted
        origin = record.get("origin")
        kind = origin.get("kind") if isinstance(origin, dict) else None
        if kind in ("task-notification", "peer"):
            return False
        if self._superseded_input_uuids:
            # A steer message was appended in-turn and this unattributed result
            # closes the pre-steer step; consume one superseded slot and keep
            # the turn open for the steered response.
            self._superseded_input_uuids.pop()
            return False
        self._active_turn_result_seen = True
        return True

    def _selected_fast_mode(self) -> bool:
        from .model_options import claude_model_supports_fast

        effective_env = {**(self._validated_claude_launch_env or {}), **self.session.env}
        if not self._runtime.env_flag(effective_env, "CLAUDE_FAST_MODE"):
            return False
        model_id = effective_env.get("ANTHROPIC_MODEL")
        return claude_model_supports_fast(model_id, effective_env)

    def current_fast(self) -> bool:
        return self._selected_fast_mode()

    def _configuration_fingerprint(self, provider_env: Dict[str, str]) -> Tuple[Any, ...]:
        settings_payload = (
            json.dumps(self._validated_tab_settings_payload, sort_keys=True)
            if self._validated_tab_settings_payload is not None
            else ""
        )
        return (
            tuple(sorted(provider_env.items())),
            self._current_mode,
            bool(self.session.solo_mode),
            self._cwd,
            self._dot_system_pack,
            settings_payload,
            self._selected_fast_mode(),
        )

    def _persistent_process_Reusable(self, provider_env: Optional[Dict[str, str]] = None) -> bool:
        if self._idle_reaping:
            return False
        if not (self._conversation_id_verified or self._persistent_stream_initialized):
            return False
        proc = self._process
        if proc is None or getattr(proc, "returncode", None) is not None:
            return False
        if bool(getattr(proc, "_terminated", False)):
            return False
        if proc.stdin is None:
            return False
        if bool(getattr(proc.stdin, "_closed", False)):
            return False
        is_closing = getattr(proc.stdin, "is_closing", None)
        if callable(is_closing) and is_closing():
            return False
        if self._reader_task is None or self._reader_task.done():
            return False
        if self._persistent_eof_seen:
            return False
        if provider_env is not None and self._launch_fingerprint is not None:
            if self._configuration_fingerprint(provider_env) != self._launch_fingerprint:
                return False
        return True

    def _cancel_idle_reap_timer(self) -> None:
        self._idle_since = None
        task = self._idle_reap_task
        self._idle_reap_task = None
        if task is not None and not task.done():
            task.cancel()

    def _schedule_idle_reap_timer(self) -> None:
        self._cancel_idle_reap_timer()
        ttl = self.idle_process_ttl_s
        if ttl <= 0 or not self._persistent_process_Reusable():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._idle_since = time.monotonic()
        self._idle_reap_task = loop.create_task(self._idle_reap_after(ttl))

    async def _idle_reap_after(self, ttl: float) -> None:
        try:
            await asyncio.sleep(ttl)
            await self.reap_idle_process_if_expired(now=time.monotonic())
        except asyncio.CancelledError:
            return
        except Exception:
            self._runtime.logger().exception("claude idle process reap failed")

    def idle_process_reap_due(self, *, now: Optional[float] = None) -> bool:
        """O(1) lock-free pre-check of whether the persistent process passed its idle TTL."""
        if self._turn_in_flight or self._process is None or self._idle_since is None:
            return False
        check_now = time.monotonic() if now is None else now
        return check_now - self._idle_since >= self.idle_process_ttl_s

    async def reap_idle_process_if_expired(self, *, now: Optional[float] = None) -> bool:
        """Release the persistent Claude process if it has been idle past TTL.

        Serialized under ``_send_lock`` so an idle reap can never tear down a
        warm process while a concurrent ``send_message`` is inspecting or
        writing to its ``stdin``. Defers reaping while background work or Hub
        subagents linked to this parent Chat are still running so incoming
        subagent wakeup results can reuse the warm persistent process. Does NOT
        fail the session or clear ``_conversation_id``: the next turn seamlessly
        respawns ``claude`` with ``--resume <conversation_id>``.
        """
        if not self.idle_process_reap_due(now=now):
            return False
        from ...subagent_parent_notify import has_running_hub_subagents

        tab_id = getattr(self.session, "tab_id", "") or ""
        if self.has_pending_background_work() or has_running_hub_subagents(tab_id):
            return False
        async with self._send_lock:
            if (
                not self.idle_process_reap_due(now=now)
                or self.has_pending_background_work()
                or has_running_hub_subagents(tab_id)
            ):
                return False
            self._idle_reaping = True
            try:
                self._cancel_idle_reap_timer()
                self._launch_fingerprint = None
                self._persistent_stream_initialized = False
                await self._terminate_process()
                return True
            finally:
                self._idle_reaping = False

    def acknowledge_turn_complete(self) -> None:
        """Release the turn guard while keeping a healthy persistent process alive."""
        self._superseded_input_uuids.clear()
        self._active_stdin_payload = None
        self._active_turn_has_side_effect_or_output = False
        self._active_turn_result_seen = False
        self._active_turn_eof_recovered = False
        self._eof_recovery_replayed_uuid = None
        if self._persistent_process_Reusable():
            self._end_turn()
            self._schedule_idle_reap_timer()
            return
        super().acknowledge_turn_complete()

    async def _cancel_eof_recovery(self) -> None:
        task = self._eof_recovery_task
        current = asyncio.current_task()
        if task is None or task is current:
            return
        self._eof_recovery_task = None
        if not task.done():
            task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    def _claude_transcript_path(self) -> Optional[Path]:
        sid = self._conversation_id
        if not sid or "/" in sid or "\\" in sid or sid in {".", ".."}:
            return None
        env = self._build_env()
        config_dir_raw = env.get("CLAUDE_CONFIG_DIR", "").strip()
        if config_dir_raw:
            claude_root = Path(config_dir_raw).expanduser()
        else:
            raw_home = env.get("HOME", "").strip()
            home = Path(raw_home).expanduser() if raw_home else Path.home()
            claude_root = home / ".claude"
        cwd = os.path.realpath(self._cwd) if self._cwd else os.getcwd()
        key = re.sub(r"[/_.]", "-", cwd.lstrip("/"))
        return claude_root / "projects" / f"-{key}" / f"{sid}.jsonl"

    @staticmethod
    def _is_genuine_claude_user_record(rec: Dict[str, Any]) -> bool:
        """True for a non-sidechain human user message (excluding pure tool_result rows)."""
        if rec.get("type") != "user" or rec.get("isSidechain") is True:
            return False
        message = rec.get("message")
        if not isinstance(message, dict):
            return False
        content = message.get("content")
        if isinstance(content, str):
            return bool(content.strip())
        if not isinstance(content, list):
            return False
        return any(
            isinstance(block, dict) and block.get("type") in {"text", "image"} for block in content
        )

    def _inspect_claude_transcript(self) -> Optional[Tuple[int, set[str], bool]]:
        """Return ``(genuine_user_count, persisted_uuids, has_non_stub_record)``
        for the on-disk ``<sid>.jsonl`` transcript, or ``None`` if absent."""
        path = self._claude_transcript_path()
        if path is None:
            return None
        try:
            if not path.is_file() or path.is_symlink():
                return None
            user_count = 0
            persisted_uuids: set[str] = set()
            has_non_stub = False
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        rec = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    if rec.get("type") != "queue-operation":
                        has_non_stub = True
                    if self._is_genuine_claude_user_record(rec):
                        user_count += 1
                        rec_uuid = rec.get("uuid")
                        if isinstance(rec_uuid, str) and rec_uuid:
                            persisted_uuids.add(rec_uuid)
            return user_count, persisted_uuids, has_non_stub
        except OSError:
            return None

    def _count_claude_transcript_user_messages(self) -> Optional[int]:
        info = self._inspect_claude_transcript()
        return info[0] if info is not None else None

    async def cancel_active_turn(self) -> None:
        active_uuid = self._input_message_uuid
        was_steered = self._active_turn_steered_in_place
        had_post_send_output = self._active_turn_has_side_effect_or_output
        was_initialized = bool(
            self._persistent_stream_initialized
            and self._conversation_id_verified
            and (not was_steered or had_post_send_output)
        )
        before_count = self._claude_user_msgs_before_turn
        self._cancel_idle_reap_timer()
        await self._cancel_eof_recovery()
        self._superseded_input_uuids.clear()
        self._active_stdin_payload = None
        self._active_turn_has_side_effect_or_output = False
        self._active_turn_result_seen = False
        self._active_turn_eof_recovered = False
        self._eof_recovery_replayed_uuid = None
        self._launch_fingerprint = None
        self._persistent_stream_initialized = False
        self._active_turn_steered_in_place = False
        await super().cancel_active_turn()
        info = self._inspect_claude_transcript()
        persisted_uuids = set(self._persisted_input_uuids)
        if info is not None:
            after_count, disk_uuids, has_non_stub = info
            if disk_uuids:
                persisted_uuids = set(disk_uuids)
            if after_count == 0 and not has_non_stub:
                # Claude created a queue-operation stub before writing the user
                # record or emitting system/init; remove the stub so the next
                # turn's ``--session-id <sid>`` does not fail with "already in use".
                path = self._claude_transcript_path()
                if path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                retained = False
            elif after_count == 0:
                retained = False
            else:
                if not self._conversation_id_verified and self._conversation_id:
                    self._persist_conversation_id(self._conversation_id)
                if active_uuid and disk_uuids:
                    retained = active_uuid in disk_uuids
                else:
                    retained = after_count > (before_count or 0)
                    if retained and active_uuid:
                        persisted_uuids.add(active_uuid)
        else:
            retained = was_initialized
            if retained and active_uuid:
                persisted_uuids.add(active_uuid)
        self._persisted_input_uuids = persisted_uuids
        self._last_cancelled_persisted_uuids = set(persisted_uuids)
        if not self._conversation_id_verified:
            self._hub_runtime_guidance_injected = False
            self._dot_hidden_system_pack_delivered = False
        self._finalize_cancelled_turn_retention(retained)

    def adopt_rotated_conversation(self, conversation_id: str) -> None:
        super().adopt_rotated_conversation(conversation_id)
        # Force the next turn to spawn a fresh process bound to the rotated id.
        self._launch_fingerprint = None
        self._persistent_stream_initialized = False

    def _tab_settings_path(self) -> Optional[Path]:
        tab_id = getattr(self.session, "tab_id", None)
        if not tab_id:
            return None
        path = self._runtime.runtime_home() / "launch_env" / f"{tab_id}.settings.json"
        return path if path.exists() or path.is_symlink() else None

    def _provider_configuration_env(self) -> Dict[str, str]:
        env = self._build_env()
        settings_path = self._tab_settings_path()
        if settings_path is None:
            self._validated_tab_settings_payload = {}
            self._validated_claude_launch_env = dict(env)
            self._tab_endpoint_is_authoritative = False
            env.pop("ANTHROPIC_BASE_URL", None)
            return env
        try:
            payload = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ProviderNetworkError(
                "Claude tab settings file is unreadable or malformed"
            ) from exc
        if not isinstance(payload, dict):
            raise ProviderNetworkError("Claude tab settings file must contain a JSON object")
        settings_env = payload.get("env", {})
        if not isinstance(settings_env, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in settings_env.items()
        ):
            raise ProviderNetworkError("Claude tab settings env must contain only string values")
        self._validated_tab_settings_payload = payload
        env.update(settings_env)
        self._validated_claude_launch_env = dict(env)
        endpoint = settings_env.get("ANTHROPIC_BASE_URL")
        self._tab_endpoint_is_authoritative = isinstance(endpoint, str) and bool(endpoint.strip())
        if not self._tab_endpoint_is_authoritative:
            env.pop("ANTHROPIC_BASE_URL", None)
        return env

    async def _build_provider_env(self) -> Dict[str, str]:
        selected = await super()._build_provider_env()
        if not self._tab_endpoint_is_authoritative:
            if self._validated_claude_launch_env is None:
                raise ProviderNetworkError("Claude launch environment was not validated")
            return dict(self._validated_claude_launch_env)
        return selected

    def _write_selected_settings(self, provider_env: Dict[str, str]) -> Optional[Path]:
        mode = provider_env.get(self._runtime.network_mode_env(), "auto").strip().lower()
        if mode == "inherit":
            return None
        if not self._tab_endpoint_is_authoritative:
            if mode == "auto":
                return None
            raise ProviderEndpointUnknownError(
                "forced Claude network mode requires ANTHROPIC_BASE_URL in tab settings"
            )
        try:
            endpoint = self._runtime.resolve_endpoint("claude", provider_env)
        except ProviderEndpointUnknownError:
            if mode == "auto":
                return None
            raise
        if self._validated_tab_settings_payload is None:
            raise ProviderNetworkError("Claude tab settings were not validated before launch")
        payload = copy.deepcopy(self._validated_tab_settings_payload)
        settings_env = payload.setdefault("env", {})
        if not isinstance(settings_env, dict):
            raise ProviderNetworkError("Claude tab settings env must be an object")
        settings_env["ANTHROPIC_BASE_URL"] = endpoint
        # Claude settings env has higher precedence than the process env. Set
        # every proxy spelling so a user-level settings file cannot silently
        # restore a route that the preflight did not select.
        for lower, upper in zip(
            self._runtime.proxy_env_names()[::2], self._runtime.proxy_env_names()[1::2]
        ):
            # An explicitly empty lowercase setting disables the uppercase
            # proxy, matching the precedence used during route selection.
            value = provider_env[lower] if lower in provider_env else provider_env.get(upper, "")
            settings_env[lower] = value
            settings_env[upper] = value
        launch_dir = self._runtime.runtime_home() / "launch_env"
        launch_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, raw_path = tempfile.mkstemp(
            prefix=f"{getattr(self.session, 'tab_id', 'chat')}.network-",
            suffix=".settings.json",
            dir=str(launch_dir),
        )
        path = Path(raw_path)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream)
            os.chmod(path, 0o600)
        except Exception:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return path

    def _build_command(self, settings_path: Optional[Path] = None) -> List[str]:
        cmd = [
            "claude",
            "--print",
            "--verbose",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--include-partial-messages",
            # Teach the agent to treat the non-interactive auto-decline of
            # AskUserQuestion as "still pending in the UI — wait" rather than
            # "the user declined". A system prompt (not a user message) so it
            # is not echoed into the transcript; persists on every --resume.
            "--append-system-prompt",
            (
                f"{self._runtime.question_guidance()}\n\n{self._dot_system_pack}"
                if self._dot_system_pack
                else self._runtime.question_guidance()
            ),
        ]
        if self.session.solo_mode and self._current_mode == ChatMode.DEFAULT.value:
            cmd.append("--dangerously-skip-permissions")
        if self._current_mode == ChatMode.PLAN.value:
            cmd.extend(["--permission-mode", "plan"])
        cmd.extend(self._resume_arg())
        # Re-assert the tab env through the same per-tab settings file terminal
        # launches pass (written by ttyd_manager), so the tab's configured
        # provider wins over any user-level settings env.
        effective_settings_path = settings_path or self._tab_settings_path()
        if effective_settings_path is not None:
            cmd.extend(["--settings", str(effective_settings_path)])
        if self._selected_fast_mode() and not (
            isinstance(self._validated_tab_settings_payload, dict)
            and self._validated_tab_settings_payload.get("fastMode") is True
        ):
            cmd.extend(["--settings", json.dumps({"fastMode": True}, separators=(",", ":"))])
        return cmd

    def available_modes(self) -> List[StreamModeOption]:
        if self._runtime.help_confirms_plan_mode("claude", "--permission-mode"):
            return [self._runtime.default_mode(), self._runtime.plan_mode()]
        return [self._runtime.default_mode()]

    async def rotate_conversation(self) -> str:
        return str(uuid4())

    def _resume_arg(self) -> List[str]:
        """Claude: ``--session-id`` creates the conversation; ``--resume``
        requires it to exist. Use ``--session-id`` for the constructive
        (unverified) first turn, then ``--resume`` once the id is confirmed."""
        sid = self._conversation_id
        if not sid:
            return []
        if self._conversation_id_verified:
            return ["--resume", sid]
        return ["--session-id", sid]

    def _build_stdin(self, text: str, *, preserve_prior_uuid: bool = False) -> str:
        """Build the SDKUserMessage JSONL record for stdin.

        Envelope shape (verified against Claude Code's SDK input format):

            {"type":"user","message":{"role":"user","content":[
              {"type":"image","source":{"type":"base64","media_type":"image/png","data":"<b64>"}},
              {"type":"text","text":"<prompt>"}
            ]},"parent_tool_use_id":null,"session_id":null}

        For text-only turns the content may be a single text block or a plain
        string; we always emit a list of blocks for consistency.
        """
        content: List[Dict[str, Any]] = []
        for img in self._staged_images:
            media_type = self._runtime.detect_image_mime(img)
            if media_type is None:
                # Should have been rejected in _stage_images, but fail closed.
                raise ValueError("unsupported image format")
            b64 = base64.b64encode(img).decode("ascii")
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": b64,
                    },
                }
            )
        content.append({"type": "text", "text": text})
        if preserve_prior_uuid and self._input_message_uuid is not None:
            self._superseded_input_uuids.add(self._input_message_uuid)
        elif not preserve_prior_uuid:
            self._superseded_input_uuids.clear()
        self._input_message_uuid = str(uuid4())
        envelope = {
            "type": "user",
            "uuid": self._input_message_uuid,
            "message": {"role": "user", "content": content},
            "parent_tool_use_id": None,
            "session_id": None,
        }
        return json.dumps(envelope)

    def _has_custom_spawn_oneshot(self) -> bool:
        if "_spawn_oneshot" in self.__dict__:
            return True
        return getattr(type(self), "_spawn_oneshot", None) is not ProcessSession._spawn_oneshot

    async def _write_stdin_line(self, stdin_text: str) -> None:
        proc = self._process
        if proc is None or proc.stdin is None:
            raise RuntimeError("claude stream-json process is not running")
        payload = (stdin_text if stdin_text.endswith("\n") else stdin_text + "\n").encode("utf-8")
        proc.stdin.write(payload)
        await proc.stdin.drain()

    async def _spawn_persistent_stream(self, cmd: List[str], stdin_text: str) -> None:
        """Spawn a persistent bidirectional ``stream-json`` process and write the turn.

        Unlike ``_spawn_oneshot``, ``stdin`` is kept open after draining so
        subsequent turns and in-turn active steering messages can write directly
        to the warm process without respawning.
        """
        provider_env = self._prepared_provider_env
        self._prepared_provider_env = None
        if provider_env is None:
            provider_env = await self._build_provider_env()
        await self._terminate_process()
        self.check_delivery_admission()
        generation = self._stdout_generation
        self._stderr_buffer = b""
        self._exit_error = None
        self._persistent_eof_seen = False
        self._persistent_stream_initialized = False
        try:
            self._process = await self._spawn_subprocess(cmd, provider_env)
        except FileNotFoundError:
            self._last_error = f"provider binary not found: {cmd[0]}"
            self._end_turn()
            raise
        except OSError as exc:
            self._last_error = f"failed to launch provider: {exc}"
            self._end_turn()
            raise
        try:
            self.check_delivery_admission()
        except BaseException:
            await self._terminate_process()
            raise
        self._started = True
        self._reader_task = asyncio.create_task(self._drain_oneshot_stdout(generation))
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            await self._write_stdin_line(stdin_text)
        except BaseException:
            await self._terminate_process()
            raise

    async def _send_text(self, text: str) -> None:
        self._cancel_idle_reap_timer()
        await self._cancel_eof_recovery()
        provider_env = await self._build_provider_env()
        self.check_delivery_admission()
        stdin_text = self._build_stdin(text)
        # Clear staged images after they've been incorporated into the
        # envelope for this turn.
        self._staged_images = []
        info = self._inspect_claude_transcript()
        self._claude_user_msgs_before_turn = info[0] if info is not None else None
        if info is not None and info[1]:
            self._persisted_input_uuids = set(info[1])
        self._active_turn_steered_in_place = False
        self._active_stdin_payload = stdin_text
        self._active_turn_has_side_effect_or_output = False
        self._active_turn_result_seen = False
        self._active_turn_eof_recovered = False
        self._eof_recovery_replayed_uuid = None
        if not self._has_custom_spawn_oneshot() and self._persistent_process_Reusable(provider_env):
            try:
                self.check_delivery_admission()
                await self._write_stdin_line(stdin_text)
                return
            except (BrokenPipeError, ConnectionResetError, OSError, RuntimeError):
                # Warm process closed stdin between turns; fall through to
                # seamless respawn with --resume and the same user_message_uuid.
                self._launch_fingerprint = None
        settings_path = self._write_selected_settings(provider_env)
        cmd = self._build_command(settings_path)
        generation = self._stdout_generation + 1
        if settings_path is not None:
            self._network_settings_by_gen[generation] = settings_path
        try:
            self._prepared_provider_env = provider_env
            if self._has_custom_spawn_oneshot():
                await self._spawn_oneshot(cmd, stdin_text)
            else:
                await self._spawn_persistent_stream(cmd, stdin_text)
            self._launch_fingerprint = self._configuration_fingerprint(provider_env)
        except (Exception, asyncio.CancelledError):
            self._launch_fingerprint = None
            path = self._network_settings_by_gen.pop(generation, None)
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        finally:
            self._prepared_provider_env = None

    def can_steer_in_place(self) -> bool:
        if not (self.supports_active_steering and self._turn_in_flight):
            return False
        if (
            getattr(type(self), "_steer_text", None) is not ClaudeSession._steer_text
            or getattr(type(self), "steer_active_turn", None) is not ClaudeSession.steer_active_turn
        ):
            return True
        return bool(
            self._persistent_process_Reusable()
            or (self._eof_recovery_task is not None and not self._eof_recovery_task.done())
        )

    async def _steer_text(self, text: str) -> bool:
        """Append a user steering message to the active persistent stream-json turn."""
        if not self._turn_in_flight:
            return False
        prior_uuid = self._input_message_uuid
        prior_superseded = set(self._superseded_input_uuids)
        prior_payload = self._active_stdin_payload
        prior_before_count = self._claude_user_msgs_before_turn
        prior_persisted_uuids = set(self._persisted_input_uuids)
        info = self._inspect_claude_transcript()
        self._claude_user_msgs_before_turn = info[0] if info is not None else None
        if info is not None:
            if info[1]:
                self._persisted_input_uuids = set(info[1])
        elif (
            prior_uuid
            and not self._active_turn_steered_in_place
            and self._persistent_stream_initialized
            and self._conversation_id_verified
        ):
            self._persisted_input_uuids.add(prior_uuid)
        stdin_text = self._build_stdin(text, preserve_prior_uuid=True)
        steered_uuid = self._input_message_uuid
        self._staged_images = []
        # Atomically update the active replay payload together with
        # _input_message_uuid BEFORE awaiting stdin.drain() or an in-flight
        # EOF recovery so that a concurrent unexpected EOF recovery replays
        # the steered envelope with the matching UUID.
        self._active_stdin_payload = stdin_text
        if not self._persistent_process_Reusable():
            recovery_task = self._eof_recovery_task
            if recovery_task is not None:
                try:
                    recovered = await asyncio.shield(recovery_task)
                except (asyncio.CancelledError, Exception):
                    recovered = False
                if (
                    recovered
                    and self._process is not None
                    and self._input_message_uuid == steered_uuid
                ):
                    if self._eof_recovery_replayed_uuid == steered_uuid:
                        self._active_turn_steered_in_place = True
                        self._active_turn_has_side_effect_or_output = False
                        return True
                    try:
                        self.check_delivery_admission()
                        await self._write_stdin_line(stdin_text)
                        self._active_turn_steered_in_place = True
                        self._active_turn_has_side_effect_or_output = False
                        return True
                    except Exception:
                        pass
            self._input_message_uuid = prior_uuid
            self._superseded_input_uuids = prior_superseded
            self._active_stdin_payload = prior_payload
            self._claude_user_msgs_before_turn = prior_before_count
            self._persisted_input_uuids = prior_persisted_uuids
            return False
        target_proc = self._process
        try:
            self.check_delivery_admission()
            await self._write_stdin_line(stdin_text)
            self._active_turn_steered_in_place = True
            self._active_turn_has_side_effect_or_output = False
            return True
        except Exception:
            recovery_task = self._eof_recovery_task
            if recovery_task is not None:
                try:
                    await asyncio.shield(recovery_task)
                except (asyncio.CancelledError, Exception):
                    pass
            if (
                self._active_turn_eof_recovered
                and self._process is not None
                and self._process is not target_proc
                and self._input_message_uuid == steered_uuid
            ):
                if self._eof_recovery_replayed_uuid == steered_uuid:
                    # Concurrent active-turn EOF recovery already respawned with
                    # --resume and replayed this steered envelope on the
                    # replacement process while the old stdin.drain() failed on
                    # the dying pipe.
                    self._active_turn_steered_in_place = True
                    self._active_turn_has_side_effect_or_output = False
                    return True
                try:
                    self.check_delivery_admission()
                    await self._write_stdin_line(stdin_text)
                    self._active_turn_steered_in_place = True
                    self._active_turn_has_side_effect_or_output = False
                    return True
                except Exception:
                    pass
            await self._cancel_eof_recovery()
            self._input_message_uuid = prior_uuid
            self._superseded_input_uuids = prior_superseded
            self._active_stdin_payload = prior_payload
            self._claude_user_msgs_before_turn = prior_before_count
            self._persisted_input_uuids = prior_persisted_uuids
            return False

    async def recover_active_turn_after_eof(
        self, expected_generation: Optional[int] = None
    ) -> bool:
        """Bounded seamless recovery when a warm persistent process hits EOF mid-turn.

        If a verified persistent conversation closed stdout unexpectedly before
        producing any assistant output, tool execution, or ``result`` record for
        the active turn (e.g. the warm process exited right as ``stdin`` was
        written), respawn once with ``--resume <conversation_id>`` and replay
        the exact same ``SDKUserMessage`` envelope (preserving ``uuid`` so
        ``accepts_notification`` correlates the recovered ``result``).

        When the active turn already emitted assistant deltas or tool calls
        before the premature EOF, re-sending the prompt could duplicate tool
        side effects; mark ``_delivery_uncertain = True`` and return ``False``
        so the caller fails closed without auto-replaying.
        """
        existing = self._eof_recovery_task
        current = asyncio.current_task()
        if (
            existing is not None
            and not existing.done()
            and existing is not current
            and (
                expected_generation is None or expected_generation == self._eof_recovery_generation
            )
        ):
            try:
                return await asyncio.shield(existing)
            except (asyncio.CancelledError, Exception):
                return False
        if not self._turn_in_flight or self._active_turn_result_seen:
            return False
        if expected_generation is not None and self._stdout_generation != expected_generation:
            return False
        if self._has_custom_spawn_oneshot() or self._active_stdin_payload is None:
            return False
        if self._active_turn_has_side_effect_or_output:
            self._delivery_uncertain = True
            return False
        if self._active_turn_eof_recovered or not (
            self._conversation_id_verified or self._persistent_stream_initialized
        ):
            return False
        target_generation = (
            self._stdout_generation if expected_generation is None else expected_generation
        )
        self._eof_recovery_generation = target_generation
        task = asyncio.create_task(self._run_eof_recovery(expected_generation=target_generation))
        self._eof_recovery_task = task
        try:
            return await asyncio.shield(task)
        except (asyncio.CancelledError, Exception):
            return False
        finally:
            if self._eof_recovery_task is task and task.done():
                self._eof_recovery_task = None
                self._eof_recovery_generation = None

    async def _run_eof_recovery(self, *, expected_generation: int) -> bool:
        if not self._turn_in_flight or self._active_turn_result_seen:
            return False
        if self._stdout_generation != expected_generation:
            return False
        self._active_turn_eof_recovered = True
        self._exit_error = None
        owned_generation = expected_generation
        recovery_error: Optional[str] = None
        recovered = False
        cancelled = False
        try:
            provider_env = await self._build_provider_env()
            if not self._turn_in_flight or self._stdout_generation != expected_generation:
                return False
            settings_path = self._write_selected_settings(provider_env)
            cmd = self._build_command(settings_path)
            generation = expected_generation + 1
            if settings_path is not None:
                self._network_settings_by_gen[generation] = settings_path
            if self._reader_task is not None and self._stdout_generation == expected_generation:
                # Detach the reader task that triggered this recovery before
                # _terminate_process runs so we do not cancel the caller awaiting us.
                self._reader_task = None
            await self._terminate_process()
            owned_generation = generation
            if (
                not self._turn_in_flight
                or self._stdout_generation != generation
                or self._active_stdin_payload is None
            ):
                path = self._network_settings_by_gen.pop(generation, None)
                if path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                return False
            self.check_delivery_admission()
            replay_payload = self._active_stdin_payload
            replay_uuid = self._input_message_uuid
            self._stderr_buffer = b""
            self._exit_error = None
            self._persistent_eof_seen = False
            self._persistent_stream_initialized = False
            proc = await self._spawn_subprocess(cmd, provider_env)
            if not self._turn_in_flight or self._stdout_generation != generation:
                await self._terminate_subprocess(proc, self._process_group)
                self._process_group = 0
                path = self._network_settings_by_gen.pop(generation, None)
                if path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                return False
            self._process = proc
            try:
                self.check_delivery_admission()
            except BaseException:
                owned_generation = self._stdout_generation + 1
                await self._terminate_process()
                raise
            self._started = True
            self._reader_task = asyncio.create_task(self._drain_oneshot_stdout(generation))
            self._stderr_task = asyncio.create_task(self._drain_stderr())
            # Refresh replay_payload/replay_uuid right before writing in case an
            # in-flight _steer_text updated _active_stdin_payload while recovery
            # was awaiting _terminate_process or _spawn_subprocess.
            if self._active_stdin_payload is not None:
                replay_payload = self._active_stdin_payload
                replay_uuid = self._input_message_uuid
            self._eof_recovery_replayed_uuid = replay_uuid
            await self._write_stdin_line(replay_payload)
            self._launch_fingerprint = self._configuration_fingerprint(provider_env)
            recovered = True
            return True
        except asyncio.CancelledError:
            cancelled = True
            self._launch_fingerprint = None
            self._eof_recovery_replayed_uuid = None
            self._persistent_eof_seen = True
            self._persistent_stream_initialized = False
            if self._process is not None and self._stdout_generation == owned_generation:
                owned_generation = self._stdout_generation + 1
                await self._terminate_process()
            path = self._network_settings_by_gen.pop(expected_generation + 1, None)
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            return False
        except Exception as exc:
            self._launch_fingerprint = None
            self._eof_recovery_replayed_uuid = None
            self._persistent_eof_seen = True
            self._persistent_stream_initialized = False
            detail = self._runtime.redact_diagnostic(str(exc).strip())
            recovery_error = (
                f"provider active-turn EOF recovery failed: {detail}"
                if detail
                else "provider active-turn EOF recovery failed"
            )
            self._exit_error = recovery_error
            if self._process is not None and self._stdout_generation == owned_generation:
                owned_generation = self._stdout_generation + 1
                await self._terminate_process()
            path = self._network_settings_by_gen.pop(expected_generation + 1, None)
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            return False
        finally:
            if (
                not recovered
                and not cancelled
                and owned_generation != expected_generation
                and self._turn_in_flight
                and self._stdout_generation == owned_generation
                and self._reader_task is None
                and self._process is None
            ):
                self._persistent_eof_seen = True
                self._persistent_stream_initialized = False
                self._exit_error = (
                    recovery_error or self._exit_error or "provider active-turn EOF recovery failed"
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
                        self._note_drained_record(record)
                        await self._stdout_queue.put((generation, record))
            if buffer:
                text = buffer.decode("utf-8", errors="ignore").strip()
                if text:
                    try:
                        record = json.loads(text)
                    except json.JSONDecodeError:
                        record = None
                    if isinstance(record, dict):
                        self._note_drained_record(record)
                        await self._stdout_queue.put((generation, record))
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:
            self._runtime.logger().exception("native transport stdout drain failed")
        finally:
            try:
                if cancelled:
                    await self._stdout_queue.put((generation, None))
                    return
                if generation == self._stdout_generation:
                    self._persistent_eof_seen = True
                    self._launch_fingerprint = None
                    self._persistent_stream_initialized = False
                    if await self.recover_active_turn_after_eof(expected_generation=generation):
                        return
                    if self._stdout_generation != generation:
                        # Active-turn EOF recovery already terminated proc and
                        # advanced _stdout_generation (and on failure published
                        # the terminal sentinel for the current generation).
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
                if returncode != 0:
                    stderr_text = self._runtime.redact_diagnostic(
                        self._stderr_buffer.decode("utf-8", errors="ignore").strip()
                    )
                    self._exit_error = f"provider exited with code {returncode}" + (
                        f": {stderr_text}" if stderr_text else ""
                    )
                await self._stdout_queue.put((generation, None))
            finally:
                path = self._network_settings_by_gen.pop(generation, None)
                if path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass

    def _note_drained_record(self, record: Dict[str, Any]) -> None:
        """Track stream progress at drain time for bounded active-turn EOF recovery."""
        rtype = record.get("type")
        if rtype == "system" and record.get("subtype") == "init":
            self._persistent_stream_initialized = True
            if self._input_message_uuid and not self._active_turn_steered_in_place:
                self._persisted_input_uuids.add(self._input_message_uuid)
            sid = record.get("session_id")
            if isinstance(sid, str) and sid:
                self._persist_conversation_id(sid)
                self._handshake_complete = True
            return
        if rtype == "assistant":
            self._persistent_stream_initialized = True
            self._active_turn_has_side_effect_or_output = True
            if self._input_message_uuid and not self._active_turn_steered_in_place:
                self._persisted_input_uuids.add(self._input_message_uuid)
            return
        if rtype == "stream_event":
            self._persistent_stream_initialized = True
            ev = record.get("event")
            if isinstance(ev, dict) and ev.get("type") in {
                "content_block_start",
                "content_block_delta",
                "content_block_stop",
                "message_stop",
            }:
                self._active_turn_has_side_effect_or_output = True
                if self._input_message_uuid and not self._active_turn_steered_in_place:
                    self._persisted_input_uuids.add(self._input_message_uuid)
            return
        if rtype == "result":
            if self._input_message_uuid is None:
                self._active_turn_result_seen = True
                return
            linked: set[str] = set()
            singular = record.get("user_message_uuid")
            if isinstance(singular, str) and singular:
                linked.add(singular)
            plural = record.get("user_message_uuids")
            if isinstance(plural, list):
                linked.update(value for value in plural if isinstance(value, str) and value)
            if linked:
                if self._input_message_uuid in linked:
                    self._active_turn_result_seen = True
                return
            origin = record.get("origin")
            kind = origin.get("kind") if isinstance(origin, dict) else None
            if kind in ("task-notification", "peer"):
                return
            if not self._superseded_input_uuids:
                self._active_turn_result_seen = True

    async def stop(self) -> None:
        self._cancel_idle_reap_timer()
        await self._cancel_eof_recovery()
        self._superseded_input_uuids.clear()
        self._active_stdin_payload = None
        self._eof_recovery_replayed_uuid = None
        self._launch_fingerprint = None
        self._persistent_stream_initialized = False
        await super().stop()
        for path in self._network_settings_by_gen.values():
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        self._network_settings_by_gen.clear()

    def _stage_images(self, images: List[bytes]) -> None:
        """Stage images for the next turn's user message content blocks.

        Images are validated by magic bytes and stored as raw bytes; they are
        base64-encoded into the SDKUserMessage envelope on the next
        ``_send_text`` or ``_steer_text`` call.
        """
        if not images:
            return
        for img in images:
            media_type = self._runtime.detect_image_mime(img)
            if media_type is None:
                raise ValueError("unsupported image format or not an image")
            self._staged_images.append(img)

    def _clear_staged_images(self) -> None:
        self._staged_images = []

    def maybe_capture_conversation_id(self, record: Dict[str, Any]) -> None:
        """Extract the conversation id from Claude's system init record.

        Claude emits a top-level ``{type:"system", subtype:"init",
        session_id:"..."}`` record at the start of each ``--print`` run. That
        ``session_id`` is the value to pass to ``--resume`` on the next turn.
        ``message_start.message.id`` is a per-message id, not the conversation
        id, so it must NOT be used for resume.
        """
        rtype = record.get("type")
        if rtype == "assistant":
            self._persistent_stream_initialized = True
            self._active_turn_has_side_effect_or_output = True
            return
        if rtype == "stream_event":
            self._persistent_stream_initialized = True
            ev = record.get("event")
            if isinstance(ev, dict) and ev.get("type") in {
                "content_block_start",
                "content_block_delta",
                "content_block_stop",
                "message_stop",
            }:
                self._active_turn_has_side_effect_or_output = True
            return
        if rtype != "system":
            return
        if record.get("subtype") != "init":
            return
        self._persistent_stream_initialized = True
        sid = record.get("session_id")
        if isinstance(sid, str) and sid:
            self._persist_conversation_id(sid)
            self._handshake_complete = True
