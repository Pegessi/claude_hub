"""MASO session HTTP transport. No MASO CLI or local trajectory access.

The session subscribes before posting its first message and stays subscribed across runs. Initial replay/snapshots
establish a baseline, not UI backfill. MASO owns model context and condensation;
Hub's event store owns the immutable display timeline. A broken SSE connection
fails the turn rather than guessing continuity from MASO's bounded, resettable
event IDs or retrying a possibly accepted prompt.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit

import httpx

from claude_hub.services.maso_session_archive import (
    retire_adopted_session,
    retire_unowned_allocation,
)
from claude_hub.services.runtime_isolation import resolve_runtime_home

from ...config import settings
from ...models import (
    AgentStreamEvent,
    AgentStreamEventType,
    StreamCapabilities,
    StreamModelOption,
    StreamReasoningEffortOption,
)
from .fork_seed import build_seed_body, discard_seed_sidecar, write_seed_sidecar
from .native import ProviderSession, _detect_image_mime
from .store import AgentStreamStore

DEFAULT_MASO_BASE_URL = "http://127.0.0.1:9796"
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_IMAGE_CHUNK_BYTES = 512 * 1024
_IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_UNCERTAIN_MESSAGE = (
    "MASO message acceptance is uncertain. Further sends are refused for this Chat. "
    "The service may still execute the message; inspect and stop the session in MASO."
)


def configured_maso_base_url(env: Dict[str, str]) -> Optional[str]:
    """Chat override > process override > service startup configuration."""
    return env.get("MASO_BASE_URL") or os.environ.get("MASO_BASE_URL") or settings.maso_base_url


def maso_base_url(env: Dict[str, str]) -> str:
    value = configured_maso_base_url(env)
    if not value:
        # Port shorthand is a startup setting; Chat presets use a URL so the
        # existing UI preflight and admission select the same service.
        port_value = os.environ.get("MASO_PORT")
        if port_value:
            try:
                if (
                    not port_value.isascii()
                    or not port_value.isdecimal()
                    or not 1 <= int(port_value) <= 65535
                ):
                    raise ValueError
            except ValueError:
                raise ValueError("MASO_PORT must be an integer from 1 to 65535") from None
            value = f"http://127.0.0.1:{int(port_value)}"
        else:
            value = DEFAULT_MASO_BASE_URL
    value = value.rstrip("/")
    try:
        parsed = urlsplit(value)
        port = parsed.port
        httpx.URL(value)
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("invalid port")
    except (ValueError, httpx.InvalidURL):
        raise ValueError("MASO_BASE_URL must be a valid HTTP(S) URL") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError("MASO_BASE_URL must be an HTTP(S) URL without credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("MASO_BASE_URL must not contain a query or fragment")
    return value


def pinned_deployment_labels() -> Dict[str, str]:
    """Read installation-specific deployment labels from a private JSON file.

    Catalog labels remain authoritative. Missing or malformed files are ignored.
    """
    override = os.environ.get("CLAUDE_HUB_MASO_DEPLOYMENT_LABELS_FILE")
    path = (
        Path(override).expanduser()
        if override
        else resolve_runtime_home() / "maso_deployment_labels.json"
    )
    try:
        labels = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    if not isinstance(labels, dict):
        return {}
    return {
        key: value
        for key, value in labels.items()
        if isinstance(key, str) and isinstance(value, str)
    }


def _model_options(rows: Any) -> List[StreamModelOption]:
    if not isinstance(rows, list):
        raise RuntimeError("MASO returned an invalid model catalog")
    options: List[StreamModelOption] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("deprecated") is True:
            continue
        key = row.get("selector_primary_key") or row.get("key")
        if not isinstance(key, str) or not key or key in seen:
            continue
        variants = row.get("selector_variants", [])
        efforts: List[StreamReasoningEffortOption] = []
        effort_ids: set[str] = set()
        if isinstance(variants, list):
            for variant in variants:
                if not isinstance(variant, dict):
                    continue
                mode, model = variant.get("mode"), variant.get("key")
                if not isinstance(mode, str) or not isinstance(model, str):
                    continue
                effort_id = mode if mode not in effort_ids else model
                if effort_id in effort_ids:
                    continue
                effort_ids.add(effort_id)
                efforts.append(
                    StreamReasoningEffortOption(
                        id=effort_id,
                        label=str(variant.get("label") or effort_id),
                        provider_model_id=model,
                    )
                )
        seen.add(key)
        options.append(
            StreamModelOption(
                id=key,
                label=key,
                provider_model_id=key,
                # The upstream endpoint, which is what quota rows and health
                # samples name; the model picker itself shows ``key``.
                description=str(row.get("model_name") or ""),
                default_reasoning_effort=next(
                    (item.id for item in efforts if item.provider_model_id == key), None
                ),
                supported_reasoning_efforts=(
                    efforts
                    if len(efforts) > 1 or any(item.provider_model_id != key for item in efforts)
                    else []
                ),
            )
        )
    return options


def endpoint_labels(rows: Any) -> Dict[str, str]:
    """Model names for every upstream endpoint a quota row can name.

    `_model_options` keeps one option per selector group, so a group whose rows
    disagree about their endpoint would lose the extra endpoints. This reads the
    raw catalog instead: every row names one endpoint, and a row that is its
    group's `selector_primary_key` names the whole group. First row wins per
    endpoint, which keeps the result stable when the catalog repeats one.
    """
    if not isinstance(rows, list):
        return {}
    primary: Dict[str, str] = {}
    labels: Dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("deprecated") is True:
            continue
        endpoint, key = row.get("model_name"), row.get("key")
        if not isinstance(endpoint, str) or not endpoint or not isinstance(key, str) or not key:
            continue
        display_name = row.get("display_name")
        label = display_name if isinstance(display_name, str) and display_name else key
        labels.setdefault(endpoint, label)
        if row.get("selector_primary_key") == key:
            primary.setdefault(endpoint, label)
    return {endpoint: primary.get(endpoint, label) for endpoint, label in labels.items()}


async def maso_endpoint_labels(client: httpx.AsyncClient) -> Dict[str, str]:
    """Best-effort endpoint names, read on a caller's already-open client.

    Quota is a passive display surface: a missing or broken catalog degrades to
    "no names", never to a failed reading.
    """
    try:
        async with asyncio.timeout(2.0):
            response = await client.get("/api/models", timeout=2.0)
            response.raise_for_status()
            return endpoint_labels(response.json())
    except (httpx.HTTPError, TimeoutError, ValueError, RuntimeError):
        return {}


class MasoServiceUnavailable(RuntimeError):
    """A bounded, read-only readiness check failed without creating a session."""


async def maso_model_catalog(
    client: httpx.AsyncClient,
) -> Tuple[List[StreamModelOption], str]:
    try:
        # Bound the entire probe, not just each individual request. Neither
        # endpoint invokes a model, creates a session, or changes MASO state.
        async with asyncio.timeout(3.0):
            response = await client.get("/api/models", timeout=2.0)
            response.raise_for_status()
            models = _model_options(response.json())
            if not models:
                raise MasoServiceUnavailable(
                    "MASO has no usable models configured. Configure a model, then retry."
                )
            response = await client.get("/api/models/default", timeout=2.0)
            response.raise_for_status()
            default = response.json()
            key = default.get("key") if isinstance(default, dict) else None
            keys = {model.provider_model_id for model in models}
            keys.update(
                effort.provider_model_id
                for model in models
                for effort in model.supported_reasoning_efforts
            )
            if not isinstance(key, str) or not key or key not in keys:
                raise MasoServiceUnavailable(
                    "MASO has no usable default model. Configure a default model, then retry."
                )
            return models, key
    except MasoServiceUnavailable:
        raise
    except httpx.HTTPStatusError as exc:
        raise MasoServiceUnavailable(
            f"MASO service is unavailable (HTTP {exc.response.status_code}). "
            "Check the MASO service, then retry."
        ) from None
    except (httpx.HTTPError, TimeoutError):
        raise MasoServiceUnavailable(
            "MASO service is unavailable and cannot be used. "
            "Start MASO or check its service address, then retry."
        ) from None
    except (ValueError, RuntimeError):
        raise MasoServiceUnavailable(
            "The configured endpoint is not a usable MASO service. "
            "Check its address, then retry."
        ) from None


async def check_maso_service(
    env: Dict[str, str],
) -> Tuple[List[StreamModelOption], str]:
    async with httpx.AsyncClient(
        base_url=maso_base_url(env), trust_env=False, timeout=2.0
    ) as client:
        return await maso_model_catalog(client)


def _plugin_statuses_active(plugin_statuses: Any) -> bool:
    if not isinstance(plugin_statuses, dict):
        return False
    for bucket in plugin_statuses.values():
        if not isinstance(bucket, dict):
            continue
        for spec in bucket.values():
            if isinstance(spec, dict) and bool(spec) and spec.get("active") is not False:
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


class MasoHttpSession(ProviderSession):
    adapter_id = "maso_http"
    _active_liveness_poll_s: float = 30.0
    # Capability flags (HTTP-chunked images, tool timeline, HTTP confirm
    # cards, Hub-managed goals, tree settlement completion) come from the
    # ProviderSpec registry via SessionCore property defaults.

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self._conversation_id_verified and not self.session.env.get("MASO_BASE_URL"):
            raise ValueError("MASO session endpoint is unverified; create a new MASO Chat")
        self._base = maso_base_url(self.session.env)
        self._client: Optional[httpx.AsyncClient] = None
        self._root_agent_id: Optional[str] = None
        self._effective_model: Optional[str] = None
        self._default_model: Optional[str] = None
        self._stream_ready: Optional[asyncio.Future[None]] = None
        self._accept_events = False
        self._root_started = False
        self._active_agents: set[str] = set()
        self._tree_end: Optional[Dict[str, Any]] = None
        self._tree_open = False
        self._activity_serial = 0
        self._last_stream_activity_at = (
            asyncio.get_running_loop().time() if self._has_running_loop() else 0.0
        )
        self._submission_serial = 0
        self._submission_in_progress = False
        self._awaiting_message_id: Optional[str] = None
        self._stream_failed_generation: Optional[int] = None
        self._pending_confirmations: Dict[str, str] = {}
        self._needs_abort = False
        self._delivery_path = AgentStreamStore(
            self.session.workspace_id, self.session.id
        ).path.with_suffix(".maso-delivery.json")
        self._message_id: Optional[str] = None
        self._pending_message_ids: List[str] = []
        self._delivery_uncertain = False
        self._post_acknowledged = False
        self._staged_images: List[bytes] = []
        self._guidance_in_this_send = False
        self._pending_rotation: Optional[Tuple[str, Optional[Dict[str, Any]]]] = None
        self._adoption_journal: Optional[Dict[str, Any]] = None
        if self._delivery_path.exists():
            try:
                delivery = json.loads(self._delivery_path.read_text())
                if delivery["base_url"] != self._base:
                    raise ValueError("delivery identity mismatch")
                adopted_id = delivery.get("adopted_session_id")
                if isinstance(adopted_id, str) and adopted_id:
                    if self._conversation_id_verified and self._conversation_id not in {
                        delivery["session_id"],
                        adopted_id,
                    }:
                        raise ValueError("delivery identity mismatch")
                    self._adoption_journal = delivery
                    self._finish_conversation_adoption()
                else:
                    if (
                        self._conversation_id_verified
                        and delivery["session_id"] != self._conversation_id
                    ):
                        raise ValueError("delivery identity mismatch")
                    self._message_id = str(uuid.UUID(delivery["message_id"]))
                    raw_pending = delivery.get("pending_message_ids")
                    if isinstance(raw_pending, list):
                        self._pending_message_ids = [
                            str(uuid.UUID(item)) for item in raw_pending if isinstance(item, str)
                        ]
                    if self._message_id not in self._pending_message_ids:
                        self._pending_message_ids.append(self._message_id)
                    self._delivery_uncertain = delivery.get("uncertain") is True
                    self._post_acknowledged = (
                        delivery.get("post_acknowledged") is True or not self._delivery_uncertain
                    )
                    self._needs_abort = delivery.get("abort_required") is True
                    turn_id = delivery.get("turn_id")
                    if isinstance(turn_id, str) and turn_id:
                        self._quarantined_turn_id = turn_id
                    elif self._delivery_uncertain or self._needs_abort:
                        self._quarantined_turn_id = self._recover_legacy_quarantined_turn_id()
                    if not self._conversation_id_verified:
                        self._persist_conversation_id(delivery["session_id"])
            except (OSError, ValueError, KeyError, TypeError):
                raise ValueError("MASO pending delivery identity could not be verified") from None

    def _read_store_events_sync(self) -> List[AgentStreamEvent]:
        store = AgentStreamStore(self.session.workspace_id, self.session.id)
        if not store.has_events():
            return []
        # Recovery must include the latest turns even in a long conversation.
        # Iterate only this Chat's durable timeline; do not truncate at a page.
        return list(store.iter_events())

    def _recover_legacy_quarantined_turn_id(self) -> Optional[str]:
        events = self._read_store_events_sync()
        rejected = {
            event.turn_id
            for event in events
            if event.type == AgentStreamEventType.TURN_COMPLETED
            and event.payload.get("delivery_rejected") is True
        }
        candidates: set[str] = set()
        for event in events:
            if event.turn_id in rejected:
                continue
            if not event.turn_id:
                continue
            if event.type == AgentStreamEventType.TURN_STARTED:
                candidates.add(event.turn_id)
            elif event.type == AgentStreamEventType.TURN_COMPLETED:
                status = event.payload.get("status")
                if status in {"completed", "success"}:
                    candidates.clear()
        # Old versions also left locally rejected ghost starts without a
        # delivery_rejected marker. Multiple unresolved turns cannot safely be
        # correlated to the sidecar UUID; expose untargeted recovery instead.
        return next(iter(candidates)) if len(candidates) == 1 else None

    def _rotated_conversation_seed(self) -> Optional[str]:
        events = self._read_store_events_sync()
        completed_turns = {
            event.turn_id
            for event in events
            if event.type == AgentStreamEventType.TURN_COMPLETED
            and event.turn_id
            and event.payload.get("delivery_rejected") is not True
            and (
                event.payload.get("status") in {"completed", "success"}
                or event.payload.get("steered") is True
            )
        }
        return build_seed_body([event for event in events if event.turn_id in completed_turns])

    def _build_command(self) -> List[str]:
        raise NotImplementedError("MASO uses HTTP, not a provider executable")

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # The local service must not inherit Hub's upstream-model proxy.
            self._client = httpx.AsyncClient(base_url=self._base, trust_env=False, timeout=10.0)
        return self._client

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = await self._http().request(method, path, **kwargs)
            response.raise_for_status()
            return None if response.status_code == 204 else response.json()
        except httpx.HTTPStatusError as exc:
            # Provider error bodies/URLs may contain credentials or prompts.
            raise RuntimeError(
                f"MASO {method} {path} returned HTTP {exc.response.status_code}"
            ) from None
        except httpx.HTTPError as exc:
            raise RuntimeError(f"MASO {method} request failed ({type(exc).__name__})") from None
        except ValueError:
            raise RuntimeError(f"MASO {method} returned invalid JSON") from None

    def _path(self, suffix: str) -> str:
        if not self._conversation_id or not self._conversation_id_verified:
            raise RuntimeError("MASO session has not been created")
        return self._path_for(self._conversation_id, suffix)

    def _path_for(self, conversation_id: str, suffix: str) -> str:
        return f"/api/sessions/{quote(conversation_id, safe='')}/{suffix}"

    async def start(self) -> None:
        # Opening a Chat or fetching its model catalog must not create a MASO
        # session. Creation/resume happens only when a user actually sends.
        self._started = True

    async def _prepare_for_send(self) -> None:
        if self._adoption_journal is not None:
            self._finish_conversation_adoption()
        if self._current_mode != "default":
            raise ValueError("MASO Chat only supports default mode")
        if self._delivery_uncertain:
            if not await self._reconcile_uncertain_delivery():
                raise RuntimeError(_UNCERTAIN_MESSAGE)
        if self._stream_failed_generation == self._stdout_generation:
            raise RuntimeError(self._last_error or "MASO stream interrupted; inspect the session")
        if self._needs_abort:
            # Resume first so a persisted MASO session has an active broker.
            await self._request("GET", self._path("status"))
            await self._abort_and_wait()

    async def _pending_message_is_absent(self, message_id: str) -> bool:
        path = self._path(f"messages/pending/{quote(message_id, safe='')}")
        try:
            response = await self._http().request("GET", path)
        except httpx.HTTPError:
            return False
        return response.status_code == 404

    async def _delete_pending_message(self, message_id: str) -> None:
        path = self._path(f"messages/pending/{quote(message_id, safe='')}")
        try:
            response = await self._http().request("DELETE", path)
            if response.status_code != 404:
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"MASO DELETE {path} returned HTTP {exc.response.status_code}"
            ) from None
        except httpx.HTTPError as exc:
            raise RuntimeError(f"MASO DELETE request failed ({type(exc).__name__})") from None

    @staticmethod
    def _status_is_idle(status: Any) -> bool:
        return (
            isinstance(status, dict)
            and isinstance(status.get("agent_id"), str)
            and status.get("is_running") is False
            and status.get("status") == "idle"
            and not _tree_is_active(status)
        )

    async def _reconcile_uncertain_delivery(self) -> bool:
        if (
            self._needs_abort
            or not self._post_acknowledged
            or not self._conversation_id
            or not self._conversation_id_verified
            or not self._message_id
        ):
            return False
        serial = self._activity_serial
        try:
            first_status = await self._request("GET", self._path("status"))
        except RuntimeError:
            return False
        if not self._status_is_idle(first_status):
            return False
        pending_ids = list(self._pending_message_ids)
        if self._message_id and self._message_id not in pending_ids:
            pending_ids.append(self._message_id)
        for pending_id in pending_ids:
            if not await self._pending_message_is_absent(pending_id):
                return False
        try:
            second_status = await self._request("GET", self._path("status"))
        except RuntimeError:
            return False
        if (
            not self._status_is_idle(second_status)
            or second_status.get("agent_id") != first_status.get("agent_id")
            or self._activity_serial != serial
        ):
            return False
        await self._close_stream()
        self._stream_failed_generation = None
        self._last_error = None
        self._apply_session_status(second_status)
        self._clear_delivery()
        return True

    async def prepare_capabilities(self) -> None:
        try:
            self._available_models, self._default_model = await maso_model_catalog(self._http())
            self._last_error = None
        except RuntimeError as exc:
            self._available_models = []
            self._last_error = str(exc)

    def current_model(self) -> Optional[str]:
        return self.session.env.get("MASO_MODEL") or self._effective_model or self._default_model

    def current_reasoning_effort(self) -> Optional[str]:
        model = self.current_model()
        return next(
            (
                effort.id
                for option in self._available_models
                for effort in option.supported_reasoning_efforts
                if effort.provider_model_id == model
            ),
            None,
        )

    def capabilities(self) -> StreamCapabilities:
        recovery_required = bool(
            self._delivery_uncertain or self._needs_abort or self._adoption_journal is not None
        )
        quarantined_turn_id = self._quarantined_turn_id if recovery_required else None
        return StreamCapabilities(
            structured=self._last_error is None and self._current_mode == "default",
            adapter_id=self.adapter_id,
            schema_version=self.schema_version,
            supports_tool_timeline=self.supports_tool_timeline,
            supports_approval_ui=self.supports_approval_ui,
            supports_images=self.supports_images,
            supports_goals=self.supports_goals,
            goal_execution_owner=self.goal_execution_owner,
            goal_usage_quality=self.goal_usage_quality,
            available_models=self._available_models,
            available_modes=self.available_modes(),
            current_mode=self._current_mode,
            current_model=self.current_model(),
            current_reasoning_effort=self.current_reasoning_effort(),
            unavailable_reason=self._last_error,
            metadata_cacheable=False,
            recovery_required=recovery_required,
            quarantined_turn_id=quarantined_turn_id,
        )

    async def _with_first_turn_prefixes(self, text: str) -> Tuple[str, bool]:
        guidance_was_injected = self._hub_runtime_guidance_injected
        prompt, seeded = await super()._with_first_turn_prefixes(text)
        self._guidance_in_this_send = (
            not guidance_was_injected and self._hub_runtime_guidance_injected
        )
        if prompt != text and prompt:
            # A service-side tool process cannot inherit this Hub tab's env.
            prompt = (
                "MASO HTTP transport: for Hub CLI tool calls, first export "
                f"CLAUDE_HUB_TAB_ID={shlex.quote(self.session.tab_id)} in that shell command. "
                "This is the current Chat's ID supplied by Hub.\n\n" + prompt
            )
        return prompt, seeded

    async def _create_session(self, *, rotation: bool = False) -> Tuple[str, Dict[str, Any]]:
        created = await self._request(
            "POST",
            "/api/sessions",
            json={
                "agent_name": "MASOAgent",
                "working_dir": self._cwd or None,
                "model": self.session.env.get("MASO_MODEL") or None,
                "isolation": "shared",
                "inject_memory": False,
                # Hub owns durable scheduling; provider jobs target identities
                # retired by rotation/exit instead of the stable Hub tab.
                "runtime_options": {"cron.enabled": False},
            },
        )
        conversation_id = created.get("session_id") if isinstance(created, dict) else None
        if not isinstance(conversation_id, str) or not conversation_id:
            raise RuntimeError("MASO returned an invalid session identity")
        if rotation:
            self._pending_rotation = (conversation_id, None)
        else:
            # No prompt may reach an allocation whose local ownership failed
            # to persist. Reuse the adoption journal for retry/cold recovery.
            try:
                self._commit_rotated_conversation(
                    conversation_id, seed_prior_history=False, initial_allocation=True
                )
            except BaseException:
                if self._adoption_journal is None and not self._delivery_path.exists():
                    retire_unowned_allocation(self._base, conversation_id)
                raise
        try:
            status: Any = await self._request("GET", self._path_for(conversation_id, "status"))
            if not isinstance(status, dict) or not isinstance(status.get("agent_id"), str):
                raise RuntimeError("MASO returned an invalid session status")
        except BaseException:
            if rotation:
                await self._discard_rotation(conversation_id)
            raise
        if rotation:
            self._pending_rotation = (conversation_id, status)
        return conversation_id, status

    def _apply_session_status(self, status: Dict[str, Any]) -> None:
        self._root_agent_id = status["agent_id"]
        self._effective_model = status.get("preferred_model") or status.get("model")
        self._handshake_complete = True

    async def rotate_conversation(self) -> str:
        pending = self._pending_rotation
        if pending is not None:
            await self.discard_rotated_conversation(pending[0])
        old_conversation_id = self._conversation_id
        old_verified = self._conversation_id_verified
        if old_conversation_id and old_verified:
            await self._close_stream()
            await self._request("POST", self._path_for(old_conversation_id, "exit"))
        conversation_id, _status = await self._create_session(rotation=True)
        return conversation_id

    def adopt_rotated_conversation(self, conversation_id: str) -> None:
        pending = self._pending_rotation
        if pending is None or pending[0] != conversation_id or pending[1] is None:
            raise RuntimeError("MASO has no matching prepared rotation")
        status = pending[1]
        self._commit_rotated_conversation(conversation_id, seed_prior_history=False)
        self._apply_session_status(status)
        self._needs_abort = False
        self._pending_rotation = None

    def _commit_rotated_conversation(
        self,
        conversation_id: str,
        *,
        seed_prior_history: bool = True,
        initial_allocation: bool = False,
    ) -> None:
        journal: Dict[str, Any] = {
            "base_url": self._base,
            "session_id": self._conversation_id or conversation_id,
            "adopted_session_id": conversation_id,
            "session_id_verified": self._conversation_id_verified,
            "initial_allocation": initial_allocation,
            "seed_history": (self._rotated_conversation_seed() if seed_prior_history else None),
            "uncertain": False,
            "post_acknowledged": True,
            "abort_required": False,
        }
        self._delivery_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._delivery_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(journal))
        temporary.replace(self._delivery_path)
        self._adoption_journal = journal
        self._finish_conversation_adoption()

    def _adopt_rotated_conversation_id(self, conversation_id: str) -> None:
        # The journal owns ambiguous persistence: unlike generic providers,
        # never write the previous (possibly unverified) ID back as confirmed.
        if self._conversation_id_persist is not None:
            self._conversation_id_persist(conversation_id)
        self._conversation_id = conversation_id
        self._conversation_id_verified = True
        if not (self._adoption_journal or {}).get("initial_allocation"):
            self._hub_runtime_guidance_injected = False
            self._dot_hidden_system_pack_delivered = False

    def _finish_conversation_adoption(self) -> None:
        journal = self._adoption_journal
        assert journal is not None
        # Once the journal exists, finish the same adoption after every failure
        # or restart. Never roll back/delete its candidate: persistence callbacks
        # may commit and then raise. Seed and identity must both be durable before
        # removing the journal or accepting another prompt.
        conversation_id = journal["adopted_session_id"]
        self._adopt_rotated_conversation_id(conversation_id)
        seed = journal.get("seed_history")
        if isinstance(seed, str) and seed:
            write_seed_sidecar(self.session.workspace_id, self.session.id, seed)
            self._seed_history = seed
            self._seed_history_injected = False
            # SessionCore consumes this callback once. Each subsequent recovery
            # creates a new seed whose durable copy also needs a consumer.
            if self._on_seed_consumed is None:
                self._on_seed_consumed = self._discard_recovery_seed
        self._delivery_path.unlink(missing_ok=True)
        retire_adopted_session(journal)
        self._adoption_journal = None
        self._message_id = None
        self._pending_message_ids.clear()
        self._delivery_uncertain = False
        self._post_acknowledged = False
        self._quarantined_turn_id = None
        self._needs_abort = False
        self._pending_rotation = None
        self._stream_failed_generation = None
        self._last_error = None

    async def _discard_recovery_seed(self) -> None:
        discard_seed_sidecar(self.session.workspace_id, self.session.id)

    async def discard_rotated_conversation(self, conversation_id: str) -> None:
        pending = self._pending_rotation
        if pending is None or pending[0] != conversation_id:
            return
        await self._request("POST", self._path_for(conversation_id, "exit"))
        self._pending_rotation = None

    async def _ensure_session(self) -> Dict[str, Any]:
        if not self._conversation_id_verified:
            _conversation_id, status = await self._create_session()
        else:
            status = await self._request("GET", self._path("status"))
            if not isinstance(status, dict) or not isinstance(status.get("agent_id"), str):
                raise RuntimeError("MASO returned an invalid session status")
        self._apply_session_status(status)
        # A live root/child may be handling a native SendMessage. Its status
        # is not permission to abort the tree before submitting queued input.
        await self._disable_native_cron()
        return status

    async def _disable_native_cron(self) -> None:
        # Cover existing sessions as well as fresh ones, and retain unrelated
        # overrides even on MASO versions where PATCH replaces the whole map.
        path = self._path("runtime-options")
        runtime = await self._request("GET", path)
        if not isinstance(runtime, dict) or not isinstance(runtime.get("overrides"), dict):
            raise RuntimeError(
                "MASO cannot confirm durable-scheduling policy: invalid runtime options"
            )
        if runtime["overrides"].get("cron.enabled") is not False:
            await self._request(
                "PATCH",
                path,
                json={"overrides": {**runtime["overrides"], "cron.enabled": False}},
            )
            runtime = await self._request("GET", path)
        options = runtime.get("options") if isinstance(runtime, dict) else None
        if (
            not isinstance(runtime, dict)
            or not isinstance(runtime.get("overrides"), dict)
            or runtime["overrides"].get("cron.enabled") is not False
            or not isinstance(options, list)
            or not any(
                isinstance(option, dict)
                and option.get("key") == "cron.enabled"
                and option.get("effective") is False
                for option in options
            )
        ):
            raise RuntimeError(
                "MASO must support disabling cron.enabled before Hub can send; "
                "use claude-hub schedule for durable scheduled work"
            )

    async def _abort_and_wait(self) -> Dict[str, Any]:
        self._needs_abort = True
        if self._message_id:
            self._save_delivery(
                self._message_id,
                uncertain=self._delivery_uncertain,
                post_acknowledged=self._post_acknowledged,
            )
        if not self._handshake_complete:
            await self._request("GET", self._path("status"))
        # MASO abort leaves broker messages queued and can re-wake them. Remove
        # this Hub-owned message before aborting; UUID correlation is not POST
        # idempotency. Retain the delivery sidecar until both steps succeed.
        pending_ids = list(self._pending_message_ids)
        if self._message_id and self._message_id not in pending_ids:
            pending_ids.append(self._message_id)
        for pending_id in pending_ids:
            await self._delete_pending_message(pending_id)
        await self._request("POST", self._path("control"), json={"action": "abort"})
        # MASO sets registry IDLE before its deferred cancellation finalizer
        # emits agent_end. Polling status (including indicator.running) cannot
        # fence that event from the next turn. exit closes the old SSE plugin
        # and awaits despawn's cancellation finalizers and persistence. The
        # next status request resumes this same saved session, with a fresh
        # plugin. A failed exit keeps recovery blocked before any new POST.
        await self._request("POST", self._path("exit"))
        if self._delivery_uncertain and not self._post_acknowledged:
            # MASO has no cancellation tombstone for an unacknowledged POST
            # that may still be paused before broker enqueue. Deleting pending,
            # aborting, and exiting the same session cannot prevent that delayed
            # handler from enqueueing onto the same session afterwards; allocate
            # and adopt a fresh MASO session so any late enqueue stays on the
            # retired session ID, and seed prior completed turns so the new
            # session retains conversation context.
            pending = self._pending_rotation
            if pending is not None:
                await self.discard_rotated_conversation(pending[0])
            conversation_id, status = await self._create_session(rotation=True)
            if not self._status_is_idle(status):
                await self._discard_rotation(conversation_id)
                raise RuntimeError("MASO did not confirm an idle recovery session")
            try:
                self._commit_rotated_conversation(conversation_id)
            except BaseException:
                if self._adoption_journal is None:
                    await self._discard_rotation(conversation_id)
                raise
            self._apply_session_status(status)
            self._needs_abort = False
            self._pending_rotation = None
            self._stream_failed_generation = None
            self._last_error = None
            return status
        status = await self._request("GET", self._path("status"))
        # A concurrent exit can return 200 while an earlier close is still
        # draining. Successful resume cannot register this same agent ID until
        # its old finalizers finish. An ended/non-live fallback is not proof.
        if (
            not isinstance(status, dict)
            or not isinstance(status.get("agent_id"), str)
            or status.get("is_running") is not False
            or status.get("status") != "idle"
            or _tree_is_active(status)
        ):
            raise RuntimeError("MASO did not confirm a live resumed session after exit")
        self._root_agent_id = status["agent_id"]
        self._effective_model = status.get("preferred_model") or status.get("model")
        self._clear_delivery()
        self._needs_abort = False
        self._stream_failed_generation = None
        self._last_error = None
        return status

    def _save_delivery(
        self,
        message_id: str,
        *,
        uncertain: bool = False,
        post_acknowledged: Optional[bool] = None,
        turn_id: Optional[str] = None,
    ) -> None:
        acknowledged = (not uncertain) if post_acknowledged is None else post_acknowledged
        resolved_turn_id = self._quarantined_turn_id if turn_id is None else turn_id
        if message_id not in self._pending_message_ids:
            self._pending_message_ids.append(message_id)
        payload: Dict[str, Any] = {
            "base_url": self._base,
            "session_id": self._conversation_id,
            "message_id": message_id,
            "uncertain": uncertain,
            "post_acknowledged": acknowledged,
            "abort_required": self._needs_abort,
        }
        if len(self._pending_message_ids) > 1:
            payload["pending_message_ids"] = list(self._pending_message_ids)
        if resolved_turn_id:
            payload["turn_id"] = resolved_turn_id
        self._delivery_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._delivery_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload))
        temporary.replace(self._delivery_path)
        self._message_id = message_id
        self._delivery_uncertain = uncertain
        self._post_acknowledged = acknowledged
        self._quarantined_turn_id = resolved_turn_id

    def _clear_delivery(self) -> None:
        self._delivery_path.unlink(missing_ok=True)
        self._message_id = None
        self._pending_message_ids.clear()
        self._delivery_uncertain = False
        self._post_acknowledged = False
        self._quarantined_turn_id = None

    def acknowledge_turn_complete(self) -> None:
        # A completed root run consumed its message. A transport error may
        # still need an abort; keep that recovery identity until it succeeds.
        if not self._needs_abort and self._stream_failed_generation != self._stdout_generation:
            self._clear_delivery()
        # MASO is session-persistent, not a one-shot process generation.
        self._end_turn()

    async def _close_stream(self) -> None:
        self._accept_events = False
        self._pending_confirmations.clear()
        self._tree_end = None
        self._tree_open = False
        self._awaiting_message_id = None
        self._active_agents.clear()
        self._invalidate_stdout_stream()
        task, self._reader_task = self._reader_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    def _stage_images(self, images: List[bytes]) -> None:
        # Validate the whole turn before creating a session or uploading any
        # image. MASO's limits are narrower than Hub's original-image input.
        for image in images:
            if len(image) > _MAX_IMAGE_BYTES:
                raise ValueError("MASO image input is limited to 8 MiB per image")
            if _detect_image_mime(image) not in _IMAGE_MIME_TYPES:
                raise ValueError("MASO image input requires PNG, JPEG, GIF or WebP")
        self._staged_images = list(images)

    def _clear_staged_images(self) -> None:
        self._staged_images = []

    async def _message_content(self, text: str, images: List[bytes]) -> Any:
        if not images:
            return text
        parts: List[Dict[str, str]] = [{"type": "text", "text": text}] if text else []
        try:
            async with asyncio.timeout(120.0):
                for image in images:
                    upload_id = uuid.uuid4().hex
                    uploaded: Any = None
                    for sequence, offset in enumerate(range(0, len(image), _IMAGE_CHUNK_BYTES)):
                        chunk = image[offset : offset + _IMAGE_CHUNK_BYTES]
                        uploaded = await self._request(
                            "POST",
                            self._path("images/chunk"),
                            params={
                                "upload_id": upload_id,
                                "seq": sequence,
                                "final": int(offset + len(chunk) == len(image)),
                            },
                            headers={"Content-Type": "application/octet-stream"},
                            content=chunk,
                            timeout=30.0,
                        )
                    ref = uploaded.get("ref") if isinstance(uploaded, dict) else None
                    if (
                        ref != upload_id
                        or uploaded.get("media_type") != _detect_image_mime(image)
                        or uploaded.get("bytes") != len(image)
                    ):
                        raise RuntimeError("MASO returned invalid image upload metadata")
                    parts.append({"type": "image", "image_ref": ref})
        except TimeoutError:
            raise RuntimeError("MASO image upload timed out") from None
        return parts

    async def _send_text(self, text: str) -> None:
        self._submission_serial += 1
        self._submission_in_progress = True
        self._tree_end = None
        try:
            await self._deliver_text(text)
        finally:
            self._submission_in_progress = False

    def _has_active_subagents(self) -> bool:
        return any(agent_id != self._root_agent_id for agent_id in self._active_agents) or any(
            agent_id != self._root_agent_id for agent_id in self._pending_confirmations.values()
        )

    def can_steer_in_place(self) -> bool:
        return bool(
            self.supports_active_steering
            and self.turn_in_flight
            and self._conversation_id
            and self._conversation_id_verified
            and self._reader_task is not None
            and not self._reader_task.done()
            and not self._delivery_uncertain
            and not self._needs_abort
            and self._stream_failed_generation != self._stdout_generation
            and not (self._pending_confirmations and not self._has_active_subagents())
        )

    async def _steer_text(self, text: str) -> bool:
        if not self.can_steer_in_place():
            return False
        prior_tree_end = self._tree_end
        prior_serial = self._submission_serial
        self._submission_serial += 1
        self._submission_in_progress = True
        self._tree_end = None
        try:
            await self._deliver_text(
                text,
                steering=True,
                prior_tree_end=prior_tree_end,
                prior_serial=prior_serial,
            )
            return True
        finally:
            self._submission_in_progress = False

    async def _deliver_text(
        self,
        text: str,
        *,
        steering: bool = False,
        prior_tree_end: Optional[Dict[str, Any]] = None,
        prior_serial: Optional[int] = None,
    ) -> None:
        self._last_send_was_steering = steering
        images, self._staged_images = self._staged_images, []
        generation = self._stdout_generation
        try:
            if not steering or not self._conversation_id_verified or not self._root_agent_id:
                await self._ensure_session()
            selected = self.session.env.get("MASO_MODEL")
            if selected and selected != self._effective_model:
                await self._request("PATCH", self._path("model"), json={"model": selected})
                self._effective_model = selected
            generation = self._stdout_generation
            if not self.turn_in_flight:
                raise RuntimeError("MASO turn was cancelled before message delivery")
            # Uploads cannot start a model turn. Finish them before subscribing
            # or recording uncertain delivery. Unused refs expire in MASO.
            content = await self._message_content(text, images)
            if not self.turn_in_flight or generation != self._stdout_generation:
                raise RuntimeError("MASO turn was cancelled before message delivery")
        except BaseException:
            # No prompt was posted, including when cancellation interrupts an
            # upload. Release the guard and retry first-turn guidance later.
            if steering and self.turn_in_flight and generation == self._stdout_generation:
                if self._tree_end is None:
                    self._tree_end = prior_tree_end
                if prior_serial is not None:
                    self._submission_serial = prior_serial
                self._submission_outcome_uncertain = True
            else:
                self._end_turn()
            if self._guidance_in_this_send:
                self._hub_runtime_guidance_injected = False
            raise
        self._last_stream_activity_at = asyncio.get_running_loop().time()
        if self._reader_task is None or self._reader_task.done():
            self._root_started = False
            self._stream_ready = asyncio.get_running_loop().create_future()
            self._accept_events = True
            self._reader_task = asyncio.create_task(self._consume_stream(generation))
        post_started = False
        try:
            assert self._stream_ready is not None
            await asyncio.wait_for(asyncio.shield(self._stream_ready), 10.0)
            if not self.turn_in_flight or generation != self._stdout_generation:
                raise RuntimeError("MASO turn was cancelled before message delivery")
            self.check_delivery_admission()
            message_id = str(uuid.uuid4())
            # Until the response arrives, a crash cannot distinguish rejection
            # from a request still enqueueing on the service. Persist that fact.
            self._save_delivery(message_id, uncertain=True, post_acknowledged=False)
            self._awaiting_message_id = message_id
            self._accept_events = True
            post_started = True
            await self._request(
                "POST",
                self._path("messages"),
                json={
                    "content": content,
                    "message_id": message_id,
                    "send_timing": "next_turn",
                },
            )
            self._save_delivery(
                message_id,
                uncertain=self._stream_failed_generation == generation,
                post_acknowledged=True,
            )
            if self._stream_failed_generation == generation:
                raise RuntimeError("MASO stream failed before message acceptance was confirmed")
            if not self.turn_in_flight:
                self._clear_delivery()
        except (Exception, asyncio.CancelledError):
            if post_started or not steering:
                await self._close_stream()
            if post_started:
                # A failed POST can still enqueue later. Quarantine its
                # identity, never abort unrelated native children as cleanup.
                self._submission_delivery_uncertain = True
                self._end_turn()
                raise RuntimeError(_UNCERTAIN_MESSAGE) from None
            if steering and self.turn_in_flight and generation == self._stdout_generation:
                if self._tree_end is None:
                    self._tree_end = prior_tree_end
                if prior_serial is not None:
                    self._submission_serial = prior_serial
                self._submission_outcome_uncertain = True
            else:
                self._end_turn()
            if self._guidance_in_this_send:
                self._hub_runtime_guidance_injected = False
            raise

    @property
    def keep_alive_when_idle(self) -> bool:
        # Even an all-idle status has no pending-RPC fence. Keep the subscriber
        # available to adopt a later native root wake, including without a UI.
        return self._reader_task is not None and not self._reader_task.done()

    def _queue_event(self, generation: int, kind: str, data: Dict[str, Any]) -> None:
        self._stdout_queue.put_nowait(
            (
                generation,
                {
                    "type": kind,
                    "data": data,
                    "root_agent_id": self._root_agent_id,
                    "generation": generation,
                    "submission_serial": self._submission_serial,
                },
            )
        )

    @staticmethod
    def _has_running_loop() -> bool:
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    async def _watch_settlement(self, generation: int) -> None:
        quiet_serial: Optional[int] = None
        while True:
            await asyncio.sleep(0.25)
            if (
                not self._accept_events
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
                status = await self._request("GET", self._path("status"))
                if not isinstance(status, dict) or status.get("agent_id") != self._root_agent_id:
                    raise RuntimeError("MASO returned invalid settlement status")
                if (
                    generation != self._stdout_generation
                    or not self._accept_events
                    or self._submission_in_progress
                    or self._awaiting_message_id is not None
                ):
                    continue
                if _tree_is_active(status):
                    self._queue_event(generation, "hub_tree_waiting", {})
                continue
            serial = self._activity_serial
            status = await self._request("GET", self._path("status"))
            if not isinstance(status, dict) or status.get("agent_id") != self._root_agent_id:
                raise RuntimeError("MASO returned invalid settlement status")
            if generation != self._stdout_generation:
                return
            if (
                self._tree_end is None
                or serial != self._activity_serial
                or self._submission_in_progress
                or self._awaiting_message_id is not None
            ):
                quiet_serial = None
                continue
            if self._active_agents or _tree_is_active(status):
                quiet_serial = None
                # This is verified remote liveness, not a synthetic timer
                # heartbeat: keep the manager from reaping a legitimate wait.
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
            # One owner cancels both the reader and its status monitor on Stop
            # or either channel's failure. A broken monitor cannot hang a turn.
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self._read_stream(generation))
                tasks.create_task(self._watch_settlement(generation))
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._stream_disconnected(generation)

    async def _read_stream(self, generation: int) -> None:
        kind = ""
        data_lines: List[str] = []
        baseline = False
        async with self._http().stream("GET", self._path("stream"), timeout=None) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    kind = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip(" "))
                elif line == "":
                    if data_lines:
                        data = json.loads("\n".join(data_lines))
                        if isinstance(data, dict):
                            self._last_stream_activity_at = asyncio.get_running_loop().time()
                            if kind == "indicator_snapshot":
                                baseline = True
                                self._active_agents = set(data.get("running", []))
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
                                            self._active_agents.add(aid)
                                self._root_started = bool(self._active_agents)
                                if self._stream_ready is not None and not self._stream_ready.done():
                                    self._stream_ready.set_result(None)
                            elif (
                                baseline
                                and self._accept_events
                                and kind == "status_records_snapshot"
                            ):
                                records = data.get("status_records")
                                if isinstance(records, list):
                                    for rec in records:
                                        if not isinstance(rec, dict) or not (
                                            rec.get("active") is True
                                            or rec.get("state") == "retrying"
                                        ):
                                            continue
                                        if rec.get("agent_id") == self._root_agent_id:
                                            self._root_started = True
                                        if self._root_started:
                                            self._activity_serial += 1
                                            self._queue_event(generation, "status_record", rec)
                            elif baseline and self._accept_events:
                                root = data.get("agent_id") == self._root_agent_id
                                if root and kind == "message_injected":
                                    injected_ids = {
                                        item.get("id")
                                        for item in data.get("injected", [])
                                        if isinstance(item, dict)
                                        and isinstance(item.get("id"), str)
                                    }
                                    if injected_ids:
                                        self._pending_message_ids = [
                                            mid
                                            for mid in self._pending_message_ids
                                            if mid not in injected_ids
                                        ]
                                    if (
                                        self._awaiting_message_id is not None
                                        and self._awaiting_message_id in injected_ids
                                    ):
                                        # Only this echo proves that a later end
                                        # includes our queued user input.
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
                                if self._root_started:
                                    self._activity_serial += 1
                                    agent_id = data.get("agent_id")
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
                                            root
                                            or (
                                                self._tree_end is None
                                                and self._root_agent_id not in self._active_agents
                                            )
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
                    kind, data_lines = "", []
        raise RuntimeError("MASO session event stream closed")

    async def _stream_disconnected(self, generation: int) -> None:
        self._stream_failed_generation = generation
        message = "MASO event stream disconnected; remote execution was not stopped. Inspect the MASO session before retrying."
        self._last_error = message
        if self._stream_ready is not None and not self._stream_ready.done():
            self._stream_ready.set_exception(RuntimeError("MASO event stream could not be opened"))
        elif self._accept_events and generation == self._stdout_generation:
            if self._message_id:
                self._save_delivery(
                    self._message_id,
                    uncertain=True,
                    post_acknowledged=self._post_acknowledged,
                )
            self._queue_event(generation, "hub_transport_error", {"error": message})

    def accepts_notification(self, record: Dict[str, Any]) -> bool:
        return record.get("generation") == self._stdout_generation and (
            record.get("type") != "hub_tree_settled"
            or (
                record.get("submission_serial") == self._submission_serial
                and not self._submission_in_progress
                and self._awaiting_message_id is None
            )
        )

    async def answer_pending_question(
        self,
        answers: List[Dict[str, Any]],
        *,
        expected_call_id: Optional[str] = None,
    ) -> bool:
        if expected_call_id is not None and expected_call_id not in self._pending_confirmations:
            return False
        if not self._pending_confirmations:
            # Structured card answers must never fall through as new prompts,
            # including after Stop, completion, or a backend restart.
            raise ValueError("This MASO tool confirmation is no longer pending")
        decisions: List[Tuple[str, bool]] = []
        if not answers:
            decisions = [
                (call_id, False)
                for call_id in self._pending_confirmations
                if expected_call_id is None or call_id == expected_call_id
            ]
        for entry in answers:
            question_id = entry.get("questionId")
            if not isinstance(question_id, str) or not question_id.startswith("maso-confirm:"):
                continue
            call_id = question_id[len("maso-confirm:") :]
            if expected_call_id is not None and call_id != expected_call_id:
                continue
            if call_id not in self._pending_confirmations:
                continue
            selected = entry.get("selected")
            if selected not in (["Approve"], ["Reject"]):
                raise ValueError("Select Approve or Reject for a MASO tool confirmation")
            decisions.append((call_id, selected == ["Approve"]))
        if not decisions:
            raise ValueError("This answer does not match a pending MASO tool confirmation")
        for call_id, confirmed in decisions:
            await self._request(
                "POST",
                self._path("confirm"),
                json={
                    "tool_call_id": call_id,
                    "confirmed": confirmed,
                    "agent_id": self._pending_confirmations[call_id],
                },
            )
            self._pending_confirmations.pop(call_id, None)
        return True

    async def cancel_active_turn(self) -> None:
        if self._adoption_journal is not None:
            self._finish_conversation_adoption()
            return
        if not self.turn_in_flight and not self._delivery_uncertain and not self._needs_abort:
            return
        was_steering = bool(getattr(self, "_last_send_was_steering", False))
        was_retained = bool(
            self._conversation_id_verified
            and self._post_acknowledged
            and not self._delivery_uncertain
            and (not was_steering or self._awaiting_message_id is None)
        )
        # Stop retires the Hub turn before service-side abort completes. Fence
        # late records immediately so they cannot reopen an unattributed turn.
        await self._close_stream()
        try:
            await self._abort_and_wait()
        finally:
            # Failed abort stays recorded in _needs_abort and the sidecar.
            # The next send retries only cleanup before submitting anything.
            self._end_turn()
            self._finalize_cancelled_turn_retention(was_retained)

    async def stop(self) -> None:
        try:
            if self.turn_in_flight and self._conversation_id_verified:
                await self.cancel_active_turn()
        finally:
            await self._close_stream()
            self._started = False
            self._end_turn()
            pending = self._pending_rotation
            # A failed adoption has committed its candidate to the journal.
            # Shutdown must leave it available for the next process to finish.
            if pending is not None and self._adoption_journal is None:
                await self.discard_rotated_conversation(pending[0])
            if self._client is not None:
                await self._client.aclose()

    def update_env(self, env: Dict[str, str]) -> None:
        env = dict(env)
        if not env.get("MASO_BASE_URL"):
            env["MASO_BASE_URL"] = self._base
        if maso_base_url(env) != self._base:
            raise ValueError("Create a new MASO Chat to change MASO_BASE_URL")
        super().update_env(env)
