"""Claude Code stream-json transcript adapter.

Tails ``~/.claude/projects/{slug}/{session-id}.jsonl`` — the append-only
stream-json conversation log Claude Code writes per session.

Source-location reuses the exact helpers from ``ttyd_manager`` (imported, not
duplicated): ``_claude_project_dir_for_cwd``, ``_jsonl_start_epoch``,
``_pick_backfill_session``.

Defensive: ``normalize_line`` skips any line it cannot parse (never raises);
``discover_source`` returns ``None`` when no confident match exists.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ...models import AgentStreamEvent, AgentStreamEventType, AgentType, ManagedSession
from ...models.agent_stream import (
    accumulate_provider_usage,
    combine_turn_usage_breakdown,
    diff_provider_usage,
    normalize_provider_usage,
)
from ..ttyd_manager import (
    _claude_project_dir_for_cwd,
    _jsonl_start_epoch,
    _pick_backfill_session,
)
from .base import (
    AgentStreamAdapter,
    NormalizeContext,
    is_substantive_answer,
    resolve_cwd,
    resolve_process_hint,
)
from .fork_seed import strip_fork_seed_history
from .interrupted_turn import strip_interrupted_turn_context
from .native import strip_hub_runtime_guidance


def _flatten_content(content: Any) -> str:
    """Flatten a Claude ``tool_result`` content value to a plain string."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


#: Tool name Claude Code uses to ask the user a structured question.
_ASK_USER_QUESTION_TOOL = "AskUserQuestion"


def _normalize_ask_user_question_args(
    args: Dict[str, Any],
) -> Optional[List[Dict[str, Any]]]:
    """Normalize Claude ``AskUserQuestion`` input to the approval-card shape.

    Claude's tool input is::

        {"questions": [{"question", "header", "multiSelect",
                        "options": [{"label", "description"}]}]}

    The structured timeline renders ``approval_required`` questions as
    ``{id, prompt, options: [{id, label}], allow_multiple}``. Option ids are
    set to the option label so the answer the frontend submits
    (``ask_question_response``) is self-describing: Claude's own tool call
    carries no option ids, and the next one-shot turn maps the labels back to
    its ``AskUserQuestion`` options.
    """
    raw_questions = args.get("questions")
    if not isinstance(raw_questions, list) or not raw_questions:
        return None
    normalized: List[Dict[str, Any]] = []
    for index, raw_question in enumerate(raw_questions):
        if not isinstance(raw_question, dict):
            continue
        prompt = raw_question.get("question")
        if not isinstance(prompt, str) or not prompt.strip():
            header = raw_question.get("header")
            prompt = header if isinstance(header, str) else ""
        if not prompt.strip():
            continue
        raw_options = raw_question.get("options")
        if not isinstance(raw_options, list):
            continue
        options: List[Dict[str, str]] = []
        for raw_option in raw_options:
            if not isinstance(raw_option, dict):
                continue
            label = raw_option.get("label")
            if not isinstance(label, str) or not label.strip():
                continue
            option = {"id": label, "label": label}
            # Claude asks for a tradeoff per option; it is the line the card
            # renders under the label, and dropping it here left the choice
            # with no visible consequence.
            description = raw_option.get("description")
            if isinstance(description, str) and description.strip():
                option["description"] = description.strip()
            options.append(option)
        if not options:
            continue
        normalized.append(
            {
                "id": str(index),
                "prompt": prompt,
                "allow_multiple": bool(raw_question.get("multiSelect")),
                "options": options,
            }
        )
    return normalized or None


_SUBAGENT_EVENT_TYPES = frozenset(
    {
        AgentStreamEventType.TEXT_DELTA,
        AgentStreamEventType.THINKING_DELTA,
        AgentStreamEventType.TOOL_CALL_STARTED,
        AgentStreamEventType.TOOL_CALL_COMPLETED,
        AgentStreamEventType.STATUS,
    }
)


@dataclass
class _ClaudeTurnUsage:
    epoch: Optional[int] = None
    turn_id: Optional[str] = None
    seen_message_ids: Set[str] = field(default_factory=set)
    messages_by_key: Dict[str, Tuple[Optional[str], Dict[str, Any]]] = field(default_factory=dict)
    unkeyed_messages: List[Tuple[Optional[str], Dict[str, Any]]] = field(default_factory=list)
    main: Optional[Dict[str, Any]] = None
    children: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    by_model: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    last_model: Optional[str] = None


class ClaudeJsonlAdapter(AgentStreamAdapter):
    """Adapter for Claude Code's ``~/.claude/projects/**/*.jsonl`` logs."""

    adapter_id = "claude-jsonl"
    schema_version = 1
    spec_agent_type = AgentType.CLAUDE

    def __init__(self) -> None:
        super().__init__()
        self._turn_usage: Dict[str, _ClaudeTurnUsage] = {}

    def _clear_turn_state(self, ctx: NormalizeContext) -> None:
        super()._clear_turn_state(ctx)
        if not ctx.sub_thread_id:
            self._turn_usage.pop(ctx.session_id, None)

    def migrate_turn_state(
        self,
        session_id: str,
        *,
        from_epoch: int,
        to_epoch: int,
        from_turn_id: Optional[str] = None,
        to_turn_id: Optional[str] = None,
    ) -> None:
        super().migrate_turn_state(
            session_id,
            from_epoch=from_epoch,
            to_epoch=to_epoch,
            from_turn_id=from_turn_id,
            to_turn_id=to_turn_id,
        )
        usage_state = self._turn_usage.get(session_id)
        if usage_state is not None and usage_state.epoch == from_epoch:
            usage_state.epoch = to_epoch
            usage_state.turn_id = to_turn_id

    def _get_claude_turn_usage(self, ctx: NormalizeContext) -> _ClaudeTurnUsage:
        state = self._turn_usage.get(ctx.session_id)
        if state is None or state.epoch != ctx.run_epoch or state.turn_id != ctx.turn_id:
            state = _ClaudeTurnUsage(epoch=ctx.run_epoch, turn_id=ctx.turn_id)
            self._turn_usage[ctx.session_id] = state
        return state

    def _record_assistant_message_usage(self, msg: Dict[str, Any], ctx: NormalizeContext) -> None:
        raw_usage = msg.get("usage")
        if not isinstance(raw_usage, dict):
            return
        model = msg.get("model")
        usage_input: Dict[str, Any] = dict(raw_usage)
        if isinstance(model, str) and model.strip():
            usage_input.setdefault("model", model.strip())
        usage = normalize_provider_usage(usage_input, "claude")
        if usage is None:
            return
        state = self._get_claude_turn_usage(ctx)
        raw_id = msg.get("id")
        msg_key = (
            f"{ctx.sub_thread_id or 'main'}:{raw_id}"
            if isinstance(raw_id, str) and raw_id
            else None
        )
        if msg_key is not None:
            state.seen_message_ids.add(msg_key)
            prev_entry = state.messages_by_key.get(msg_key)
            if prev_entry is not None:
                prev_u = prev_entry[1]
                prev_gross = int(prev_u.get("input", 0)) + int(prev_u.get("output", 0))
                new_gross = int(usage.get("input", 0)) + int(usage.get("output", 0))
                if new_gross < prev_gross:
                    return
            state.messages_by_key[msg_key] = (ctx.sub_thread_id, usage)
        else:
            state.unkeyed_messages.append((ctx.sub_thread_id, usage))
        self._recompute_claude_turn_usage(state)

    def consume_turn_usage(self, ctx: NormalizeContext) -> Optional[Dict[str, Any]]:
        return self._finalize_claude_turn_usage({}, ctx)

    def _recompute_claude_turn_usage(self, state: _ClaudeTurnUsage) -> None:
        state.main = None
        state.children.clear()
        state.by_model.clear()
        streamed_sub_tids = {
            sub_tid
            for mkey, (sub_tid, _) in state.messages_by_key.items()
            if sub_tid and ":agent-" not in mkey
        }
        for mkey, (sub_tid, u_item) in list(state.messages_by_key.items()):
            if sub_tid and ":agent-" in mkey and sub_tid in streamed_sub_tids:
                state.messages_by_key.pop(mkey, None)
        for sub_tid, u_item in [
            *state.messages_by_key.values(),
            *state.unkeyed_messages,
        ]:
            resolved_model = u_item.get("model")
            if isinstance(resolved_model, str) and resolved_model:
                if not sub_tid:
                    state.last_model = resolved_model
                elif state.last_model is None:
                    state.last_model = resolved_model
                state.by_model[resolved_model] = (
                    accumulate_provider_usage(
                        state.by_model.get(resolved_model), u_item, source="claude"
                    )
                    or u_item
                )
            if sub_tid:
                state.children[sub_tid] = (
                    accumulate_provider_usage(state.children.get(sub_tid), u_item, source="claude")
                    or u_item
                )
            else:
                state.main = accumulate_provider_usage(state.main, u_item, source="claude")

    def _finalize_claude_turn_usage(
        self, raw_result: Dict[str, Any], ctx: NormalizeContext
    ) -> Optional[Dict[str, Any]]:
        state = self._turn_usage.pop(ctx.session_id, None)
        result_usage = normalize_provider_usage(raw_result, "claude")
        model_usage_raw = raw_result.get("modelUsage")
        result_by_model: Dict[str, Dict[str, Any]] = {}
        primary_model: Optional[str] = state.last_model if state else None
        if isinstance(model_usage_raw, dict):
            for model_name, entry in model_usage_raw.items():
                if not isinstance(model_name, str) or not model_name.strip():
                    continue
                if not isinstance(entry, dict):
                    continue
                norm_entry = normalize_provider_usage(
                    {**entry, "model": model_name.strip()}, "claude"
                )
                if norm_entry is not None:
                    result_by_model[model_name.strip()] = norm_entry
                    if primary_model is None:
                        primary_model = model_name.strip()
        if state and state.children:
            inferred_c_mod: Optional[str] = None
            for m_k, m_ent in result_by_model.items():
                if diff_provider_usage(m_ent, state.by_model.get(m_k)) is not None:
                    inferred_c_mod = m_k
                    if m_k != state.last_model:
                        break
            fallback_c_mod = inferred_c_mod or primary_model
            if fallback_c_mod:
                recomp = False
                for mkey, (sub_tid, u_item) in list(state.messages_by_key.items()):
                    if sub_tid and not u_item.get("model"):
                        state.messages_by_key[mkey] = (
                            sub_tid,
                            {**u_item, "model": fallback_c_mod},
                        )
                        recomp = True
                if recomp:
                    self._recompute_claude_turn_usage(state)
        if result_by_model and state and state.children:
            target_sum = state.main
            for c_u in state.children.values():
                target_sum = accumulate_provider_usage(target_sum, c_u, source="claude") or c_u
            bm_sum: Optional[Dict[str, Any]] = None
            for bm_u in result_by_model.values():
                bm_sum = accumulate_provider_usage(bm_sum, bm_u, source="claude") or bm_u
            shortfall = diff_provider_usage(target_sum, bm_sum) if target_sum else None
            if shortfall is not None:
                tur_mod: Optional[str] = None
                for mkey, (sub_tid, u_item) in state.messages_by_key.items():
                    if sub_tid and ":agent-" in mkey and isinstance(u_item.get("model"), str):
                        tur_mod = u_item["model"]
                        break
                c_mod = tur_mod or primary_model
                if isinstance(c_mod, str) and c_mod:
                    result_by_model[c_mod] = (
                        accumulate_provider_usage(
                            result_by_model.get(c_mod), shortfall, source="claude"
                        )
                        or shortfall
                    )
        by_model = result_by_model or (state.by_model if state else {})
        children = dict(state.children) if state else {}
        if state and children:
            child_mids: Dict[str, List[str]] = {}
            for mkey, (sub_tid, _u_val) in state.messages_by_key.items():
                if sub_tid and sub_tid in children:
                    raw_mid = mkey.split(":", 1)[1] if ":" in mkey else mkey
                    if raw_mid:
                        child_mids.setdefault(sub_tid, []).append(raw_mid)
            for skey in state.seen_message_ids:
                if ":" in skey:
                    s_tid, s_mid = skey.split(":", 1)
                    if s_tid in children and s_mid and s_mid not in child_mids.get(s_tid, []):
                        child_mids.setdefault(s_tid, []).append(s_mid)
            for sub_tid, mids in child_mids.items():
                children[sub_tid] = {**children[sub_tid], "message_ids": mids}
        main = state.main if state else None
        if main is None and result_usage is not None and not children:
            main = result_usage
        combined = combine_turn_usage_breakdown(
            main,
            children,
            by_model=by_model or None,
            source="claude",
            model=primary_model,
        )
        if combined is not None and result_usage is not None:
            # If the top-level result usage is strictly larger than the
            # message-level sum (e.g. final-only result without assistant
            # message rows), preserve the authoritative result totals while
            # keeping child/model attribution.
            if int(result_usage.get("total", 0)) > int(combined.get("total", 0)) and not children:
                combined = combine_turn_usage_breakdown(
                    result_usage,
                    None,
                    by_model=by_model or None,
                    source="claude",
                    model=primary_model,
                )
        return combined or result_usage

    # ── source discovery ─────────────────────────────────────────────────────

    def discover_source(self, session: ManagedSession) -> Optional[Path]:
        cwd = resolve_cwd(session)
        _, agent_session_id = resolve_process_hint(session)
        project_dir = _claude_project_dir_for_cwd(cwd)
        if not project_dir.is_dir():
            return None

        if agent_session_id:
            exact = project_dir / f"{agent_session_id}.jsonl"
            if exact.is_file():
                return exact
            return None

        created = self._session_created_epoch(session)
        if created is None:
            return None
        candidates: List[tuple] = []
        for f in project_dir.glob("*.jsonl"):
            start = _jsonl_start_epoch(str(f))
            if start is None:
                continue
            candidates.append((abs(start - created), f.stem, str(f)))
        picked = _pick_backfill_session(created, candidates)
        if picked:
            return project_dir / f"{picked}.jsonl"
        return None

    @staticmethod
    def _session_created_epoch(session: ManagedSession) -> Optional[float]:
        created = session.created_at
        if isinstance(created, datetime):
            return created.timestamp()
        if isinstance(created, (int, float)):
            return float(created)
        return None

    # ── normalization ────────────────────────────────────────────────────────

    def normalize_line(self, raw: Dict[str, Any], ctx: NormalizeContext) -> List[AgentStreamEvent]:
        parent = raw.get("parent_tool_use_id") if isinstance(raw, dict) else None
        sub_thread = parent if isinstance(parent, str) and parent else None
        record_ctx = replace(ctx, sub_thread_id=sub_thread) if sub_thread else ctx
        events = self._normalize_record(raw, record_ctx)
        if not sub_thread:
            return events
        # A Task sub-agent's own messages: attribute them to its thread, so its
        # text never becomes the parent's answer (journal, chat apps).
        for event in events:
            if event.type not in _SUBAGENT_EVENT_TYPES or event.payload.get("subagent_thread"):
                continue
            event.payload = {**event.payload, "subagent_thread": sub_thread}
            for role in ("assistant", "thinking"):
                if event.message_id == f"{ctx.turn_id}:{role}":
                    event.message_id = ctx._sub_message_id(sub_thread, role)
        return events

    def _normalize_record(
        self, raw: Dict[str, Any], ctx: NormalizeContext
    ) -> List[AgentStreamEvent]:
        events: List[AgentStreamEvent] = []
        if not isinstance(raw, dict):
            return events
        if raw.get("isSidechain") or raw.get("isMeta") or raw.get("isCompactSummary"):
            return events

        top_type = raw.get("type")

        # Native stream-json emits ``stream_event`` wrappers when launched with
        # ``--include-partial-messages``. These carry real-time deltas.
        if top_type == "stream_event":
            return self._normalize_stream_event(raw.get("event"), ctx)

        # The top-level ``result`` record arrives after the final ``assistant``
        # snapshot. It is the provider's explicit turn-end marker: clear the
        # per-turn accumulator so the next turn starts from a clean state, and
        # emit ``TURN_COMPLETED`` here (not on ``message_stop``) so the final
        # assistant/tool records always precede the turn-completion event.
        #
        # The ``result`` record carries the turn's outcome: ``is_error``
        # (bool) or ``subtype`` ("success" | "error" | "cancelled"). Map these
        # to the completion status rather than unconditionally marking the
        # turn completed — a provider that errored or was cancelled must
        # surface that so the frontend can render the correct terminal state.
        if top_type == "result":
            is_error = bool(raw.get("is_error", False))
            subtype = raw.get("subtype")
            if ctx.sub_thread_id:
                self._clear_turn_state(ctx)
                if is_error or subtype == "error":
                    err = raw.get("result") or raw.get("error") or "turn failed"
                    if isinstance(err, str) and err:
                        events.append(
                            ctx.event(
                                AgentStreamEventType.STATUS,
                                {"text": err, "provider_status": "error"},
                            )
                        )
                return events
            if is_error or subtype == "error":
                err = raw.get("result") or raw.get("error") or "turn failed"
                if isinstance(err, str) and err:
                    events.append(ctx.event(AgentStreamEventType.ERROR, {"message": err}))
                status = "failed"
            elif subtype == "cancelled":
                status = "cancelled"
            else:
                status = "completed"
            completed: Dict[str, Any] = {"status": status}
            usage = self._finalize_claude_turn_usage(raw, ctx)
            self._clear_turn_state(ctx)
            if usage is not None:
                completed["usage"] = usage
            # On success the ``result`` record carries the authoritative final
            # answer in its ``result`` string (independent of how much of the
            # final message streamed as deltas). Hand it to the consumer on a
            # private key so the delivery-length backstop can substitute it when
            # the streamed/persisted text is materially shorter. The consumer
            # pops this before persistence/redaction.
            result_text = raw.get("result")
            if status == "completed" and is_substantive_answer(result_text):
                completed["_authoritative_result_text"] = result_text
            events.append(ctx.event(AgentStreamEventType.TURN_COMPLETED, completed))
            return events

        if top_type == "system" and raw.get("subtype") in {"compact_boundary", "compacted"}:
            if not ctx.sub_thread_id:
                events.append(
                    ctx.event(
                        AgentStreamEventType.STATUS,
                        {
                            "text": "Context compacted",
                            "provider_status": "context_compacted",
                        },
                    )
                )
            return events

        msg = raw.get("message")
        if not isinstance(msg, dict):
            return events

        if top_type == "assistant":
            events.extend(self._normalize_assistant(msg, ctx))
        elif top_type == "user":
            tur = raw.get("toolUseResult")
            if isinstance(tur, dict):
                aid = (
                    tur["agentId"].strip()
                    if isinstance(tur.get("agentId"), str) and tur["agentId"].strip()
                    else ""
                )
                tur_u_raw = tur.get("usage")
                raw_c = msg.get("content")
                c_list: List[Any] = raw_c if isinstance(raw_c, list) else []
                tur_u_recorded = False
                for blk in c_list:
                    if (
                        isinstance(blk, dict)
                        and isinstance(blk.get("tool_use_id"), str)
                        and blk["tool_use_id"].strip()
                    ):
                        t_uid = blk["tool_use_id"].strip()
                        st = self._get_claude_turn_usage(ctx)
                        if aid:
                            st.seen_message_ids.add(f"{t_uid}:agent-{aid}")
                            st.seen_message_ids.add(f"{t_uid}:{aid}")
                        if isinstance(tur_u_raw, dict) and not tur_u_recorded:
                            u_in = dict(tur_u_raw)
                            norm_tur_u = normalize_provider_usage(u_in, "claude")
                            if norm_tur_u is not None:
                                mkey = f"{t_uid}:agent-{aid or t_uid}"
                                st.messages_by_key[mkey] = (t_uid, norm_tur_u)
                                self._recompute_claude_turn_usage(st)
                                tur_u_recorded = True
            events.extend(self._normalize_user(msg, ctx))
        return events

    def _normalize_stream_event(self, event: Any, ctx: NormalizeContext) -> List[AgentStreamEvent]:
        events: List[AgentStreamEvent] = []
        if not isinstance(event, dict):
            return events
        etype = event.get("type")
        if etype == "message_start":
            # Each assistant message starts its own text/thinking accumulation
            # scope. A single turn can contain multiple assistant messages
            # (pre-tool thinking+tool_use, then post-tool thinking+text), and
            # the final snapshot of the second message must reconcile against
            # its own deltas rather than the first message's accumulated text.
            # Keying the scope by the provider message id covers both the live
            # native path (here) and the final-only/backfill path
            # (``_normalize_assistant``).
            msg = event.get("message")
            raw_message_id = msg.get("id") if isinstance(msg, dict) else None
            message_id = raw_message_id if isinstance(raw_message_id, str) else None
            self._begin_provider_message(ctx, message_id)
            self._mark_provider_message_started(ctx)
            if not ctx.sub_thread_id:
                events.append(ctx.event(AgentStreamEventType.TURN_STARTED, {"summary": ""}))
        elif etype == "content_block_start":
            block = event.get("content_block")
            if isinstance(block, dict) and block.get("type") == "tool_use":
                self._handle_tool_use_start(event, block, ctx)
        elif etype == "content_block_delta":
            delta = event.get("delta")
            if isinstance(delta, dict):
                dtype = delta.get("type")
                if dtype == "thinking_delta":
                    text = delta.get("thinking")
                    if isinstance(text, str) and text:
                        state = self._get_turn_state(ctx)
                        state.thinking += text
                        events.append(
                            ctx.event(AgentStreamEventType.THINKING_DELTA, {"text": text})
                        )
                elif dtype == "text_delta":
                    text = delta.get("text")
                    if isinstance(text, str) and text:
                        state = self._get_turn_state(ctx)
                        state.text += text
                        events.append(ctx.event(AgentStreamEventType.TEXT_DELTA, {"text": text}))
                elif dtype == "input_json_delta":
                    self._handle_tool_input_delta(event, delta, ctx)
        elif etype == "content_block_stop":
            self._handle_tool_use_stop(event, ctx, events)
        elif etype == "message_stop":
            # The assistant has finished generating. Do NOT emit
            # ``TURN_COMPLETED`` here: the provider may still emit a final
            # top-level ``assistant`` snapshot (and a ``result`` record) after
            # ``message_stop``. Emitting completion here would make the final
            # snapshot arrive after the turn is marked complete. The
            # accumulator is cleared and ``TURN_COMPLETED`` is emitted on the
            # top-level ``result`` record instead.
            #
            # We DO record that this assistant message closed, so at a clean
            # EOF the consumer can tell a complete stream (message stopped) from
            # a stdout that closed mid-final-message (no matching stop).
            self._mark_provider_message_stopped(ctx)
        return events

    def _handle_tool_use_start(
        self, event: Dict[str, Any], block: Dict[str, Any], ctx: NormalizeContext
    ) -> None:
        """Record a streaming tool_use block's identity and initial input."""

        index = event.get("index")
        if not isinstance(index, int):
            return
        tool_id = block.get("id")
        raw_tool_name = block.get("name")
        tool_name = raw_tool_name if isinstance(raw_tool_name, str) and raw_tool_name else "unknown"
        initial_input = block.get("input")
        if not isinstance(initial_input, dict):
            initial_input = {}
        state = self._get_turn_state(ctx)
        state.pending_tool_meta[index] = {
            "id": tool_id if isinstance(tool_id, str) else None,
            "name": tool_name,
            "input": initial_input,
        }
        state.pending_tool_inputs[index] = ""

    def _handle_tool_input_delta(
        self, event: Dict[str, Any], delta: Dict[str, Any], ctx: NormalizeContext
    ) -> None:
        """Accumulate a streaming tool argument JSON fragment."""

        index = event.get("index")
        if not isinstance(index, int):
            return
        partial = delta.get("partial_json")
        if not isinstance(partial, str):
            return
        state = self._get_turn_state(ctx)
        if index in state.pending_tool_inputs:
            state.pending_tool_inputs[index] += partial

    def _handle_tool_use_stop(
        self,
        event: Dict[str, Any],
        ctx: NormalizeContext,
        events: List[AgentStreamEvent],
    ) -> None:
        """Emit ``TOOL_CALL_STARTED`` once a tool_use block's input is complete."""

        index = event.get("index")
        if not isinstance(index, int):
            return
        state = self._get_turn_state(ctx)
        meta = state.pending_tool_meta.pop(index, None)
        raw_input = state.pending_tool_inputs.pop(index, "")
        if not meta:
            return
        tool_id = meta["id"]
        tool_name = meta["name"]
        args: Dict[str, Any] = dict(meta["input"])
        if raw_input:
            try:
                parsed = json.loads(raw_input)
                if not isinstance(parsed, dict):
                    # A tool input must be an object. Do not publish an
                    # untrustworthy streamed card or suppress the later final
                    # assistant snapshot, which may carry authoritative args.
                    return
                args.update(parsed)
            except json.JSONDecodeError:
                # A truncated native stream can leave partial JSON behind.
                # Wait for the final assistant snapshot instead of displaying
                # a raw fragment and then suppressing the complete snapshot.
                return
        if not tool_id:
            # Without a stable identity the final snapshot cannot be
            # deduplicated safely. Let it be the authoritative source.
            return
        if tool_id in state.emitted_tool_call_ids:
            # Claude 2.1.x can publish the authoritative top-level assistant
            # tool_use row before content_block_stop. In that ordering the
            # assistant row already announced the call; block stop only
            # closes the streamed input and must not announce it again.
            return
        state.emitted_tool_call_ids.add(tool_id)
        events.append(
            ctx.event(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {
                    "tool_call_id": tool_id,
                    "name": tool_name,
                    "args": args,
                },
                call_id=tool_id,
            )
        )
        if tool_name == _ASK_USER_QUESTION_TOOL:
            self._emit_ask_user_question_approval(events, tool_id, args, ctx)

    def _emit_ask_user_question_approval(
        self,
        events: List[AgentStreamEvent],
        tool_call_id: Optional[str],
        args: Dict[str, Any],
        ctx: NormalizeContext,
    ) -> None:
        """Append an ``approval_required`` event for an ``AskUserQuestion`` call.

        No-op when the input carries no renderable question (the ordinary tool
        row stays the only surface). Mirrors the Cursor ``AskQuestion`` path so
        the frontend renders the same interactive card and submits the answer
        as a follow-up message.
        """
        questions = _normalize_ask_user_question_args(args)
        if questions is None:
            return
        title: Optional[str] = None
        raw_questions = args.get("questions")
        if isinstance(raw_questions, list):
            for raw_question in raw_questions:
                if isinstance(raw_question, dict):
                    header = raw_question.get("header")
                    if isinstance(header, str) and header.strip():
                        title = header
                        break
        events.append(
            ctx.event(
                AgentStreamEventType.APPROVAL_REQUIRED,
                {
                    "tool_call_id": tool_call_id,
                    "kind": "ask_question",
                    "title": title,
                    "questions": questions,
                },
                call_id=tool_call_id,
            )
        )

    def _normalize_assistant(
        self, msg: Dict[str, Any], ctx: NormalizeContext
    ) -> List[AgentStreamEvent]:
        """Normalize a final assistant SDK message.

        When Claude is launched with ``--include-partial-messages``, the
        streaming deltas (``content_block_delta``) are followed by a final
        ``assistant`` message that contains the complete text and thinking.
        We reconcile the text/thinking against the accumulated deltas so the
        final snapshot is never appended verbatim (which would double the
        visible output). Tool-use blocks are always emitted.
        """
        events: List[AgentStreamEvent] = []
        # Final-only transcripts and backfill emit top-level ``assistant`` rows
        # directly (no ``stream_event`` wrappers). Scope text/thinking
        # accumulation to the provider message id so two assistant messages in
        # one turn (e.g. thinking+tool_use then thinking+text) each reconcile
        # against their own content. Consecutive rows sharing the same id keep
        # accumulating.
        raw_message_id = msg.get("id")
        message_id = raw_message_id if isinstance(raw_message_id, str) else None
        self._begin_provider_message(ctx, message_id)
        self._record_assistant_message_usage(msg, ctx)
        content = msg.get("content")
        if not isinstance(content, list):
            return events
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = block.get("text")
                if isinstance(text, str) and text:
                    suffix = self._reconcile_text(ctx, text)
                    if suffix is None:
                        msg_err = (
                            "assistant final text does not match streamed deltas; "
                            "cannot safely reconcile"
                        )
                        if ctx.sub_thread_id:
                            events.append(
                                ctx.event(
                                    AgentStreamEventType.STATUS,
                                    {"text": msg_err, "provider_status": "error"},
                                )
                            )
                        else:
                            events.append(
                                ctx.event(AgentStreamEventType.ERROR, {"message": msg_err})
                            )
                    elif suffix:
                        events.append(ctx.event(AgentStreamEventType.TEXT_DELTA, {"text": suffix}))
            elif btype == "thinking":
                thinking = block.get("thinking")
                if isinstance(thinking, str) and thinking:
                    suffix = self._reconcile_thinking(ctx, thinking)
                    if suffix is None:
                        msg_err = (
                            "assistant final thinking does not match streamed deltas; "
                            "cannot safely reconcile"
                        )
                        if ctx.sub_thread_id:
                            events.append(
                                ctx.event(
                                    AgentStreamEventType.STATUS,
                                    {"text": msg_err, "provider_status": "error"},
                                )
                            )
                        else:
                            events.append(
                                ctx.event(AgentStreamEventType.ERROR, {"message": msg_err})
                            )
                    elif suffix:
                        events.append(
                            ctx.event(AgentStreamEventType.THINKING_DELTA, {"text": suffix})
                        )
            elif btype == "tool_use":
                tool_name = block.get("name") or "unknown"
                tool_id = block.get("id")
                args = block.get("input")
                if not isinstance(args, dict):
                    args = {}
                tool_call_id = tool_id if isinstance(tool_id, str) else None
                # When the provider streamed this tool_use block, we already
                # emitted TOOL_CALL_STARTED from content_block_stop with the
                # assembled arguments. Skip the duplicate here so the tool
                # card appears once, in its correct interleaved position.
                if tool_call_id and tool_call_id in self._get_turn_state(ctx).emitted_tool_call_ids:
                    continue
                if tool_call_id:
                    # Claude 2.1.x normally emits this authoritative
                    # assistant row before content_block_stop. Record the id
                    # here so the later block stop is deduplicated. If block
                    # stop arrived first, the guard above handled the inverse
                    # ordering.
                    self._get_turn_state(ctx).emitted_tool_call_ids.add(tool_call_id)
                events.append(
                    ctx.event(
                        AgentStreamEventType.TOOL_CALL_STARTED,
                        {
                            "tool_call_id": tool_call_id,
                            "name": tool_name,
                            "args": args,
                        },
                        call_id=tool_call_id,
                    )
                )
                if tool_name == _ASK_USER_QUESTION_TOOL:
                    self._emit_ask_user_question_approval(events, tool_call_id, args, ctx)
        return events

    def _normalize_user(self, msg: Dict[str, Any], ctx: NormalizeContext) -> List[AgentStreamEvent]:
        events: List[AgentStreamEvent] = []
        content = msg.get("content")
        if isinstance(content, str):
            # Strip the sentinel-wrapped Hub Chat runtime guidance the
            # transport prepends on the first turn so it never reaches the
            # persisted timeline or the UI (no-op on later turns).
            content = strip_hub_runtime_guidance(content)
            # Strip the one-shot fork-seed history block the transport
            # prepends to a forked tab's first turn for the same reason.
            content = strip_fork_seed_history(content)
            content = strip_interrupted_turn_context(content)
            if content.strip() and not ctx.sub_thread_id:
                events.append(ctx.event(AgentStreamEventType.TURN_STARTED, {"summary": content}))
            return events
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") != "tool_result":
                    continue
                tool_id = block.get("tool_use_id")
                is_error = bool(block.get("is_error"))
                result = _flatten_content(block.get("content"))
                events.append(
                    ctx.event(
                        AgentStreamEventType.TOOL_CALL_COMPLETED,
                        {
                            "tool_call_id": tool_id,
                            "status": "failed" if is_error else "completed",
                            "result": result,
                        },
                        call_id=tool_id if isinstance(tool_id, str) else None,
                    )
                )
        return events
