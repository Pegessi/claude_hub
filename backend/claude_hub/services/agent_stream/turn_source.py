"""Stable provider text formats for server-authored Chat turn sources."""

from __future__ import annotations

import json
from typing import Any, Mapping

FEISHU_PROVIDER_TEXT_FORMAT_V1 = "feishu-v1"
FEISHU_PROVIDER_TEXT_FORMAT_V2 = "feishu-v2"
FEISHU_PROVIDER_TEXT_FORMAT_V3 = "feishu-v3"
_FEISHU_REQUIRED_FIELDS = ("app_id", "chat_id", "message_id", "sender_open_id")
_FEISHU_PROVIDER_INTRO_V1 = "Claude Hub verified message source (feishu-v1): "
_FEISHU_PROVIDER_INTRO_V2 = "Claude Hub verified message source (feishu-v2): "
_FEISHU_PROVIDER_INTRO_V3 = "Claude Hub verified message source (feishu-v3): "
_FEISHU_OUTPUT_GUIDANCE_V2 = (
    "Your final response will be delivered to Feishu. Write it as lightweight Markdown that "
    "can be converted reliably: use headings, lists, links, blockquotes, inline code, and "
    "fenced code blocks as needed. Avoid raw HTML, Markdown tables, or interactive cards. "
    "Do not write mentions or raw Feishu tags such as <at user_id=...>; those require a "
    "separate controlled capability."
)


def is_feishu_provider_text(text: str) -> bool:
    """The provider text of a verified Feishu message (any format version)."""

    return text.startswith(
        (_FEISHU_PROVIDER_INTRO_V1, _FEISHU_PROVIDER_INTRO_V2, _FEISHU_PROVIDER_INTRO_V3)
    )


def format_feishu_provider_text_v1(
    text: str,
    *,
    app_id: str,
    chat_id: str,
    message_id: str,
    sender_open_id: str,
) -> str:
    """Build the immutable v1 provider text for one verified Feishu message.

    This exact format is part of the edit-resend contract. Historical turns
    record its version in metadata, so future wording changes must add another
    formatter instead of changing v1 in place.
    """

    source = json.dumps(
        {
            "app_id": app_id,
            "chat_id": chat_id,
            "message_id": message_id,
            "sender_open_id": sender_open_id,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return f"{_FEISHU_PROVIDER_INTRO_V1}{source}\n\n{text}"


def format_feishu_provider_text_v2(
    text: str,
    *,
    app_id: str,
    chat_id: str,
    message_id: str,
    sender_open_id: str,
) -> str:
    """Build v2 provider text with Feishu output-format guidance."""

    source = json.dumps(
        {
            "app_id": app_id,
            "chat_id": chat_id,
            "message_id": message_id,
            "sender_open_id": sender_open_id,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return f"{_FEISHU_PROVIDER_INTRO_V2}{source}\n{_FEISHU_OUTPUT_GUIDANCE_V2}\n\n{text}"


def format_feishu_provider_text_v3(
    text: str,
    *,
    app_id: str,
    chat_id: str,
    message_id: str,
    sender_open_id: str,
    chat_type: str,
    thread_id: str | None,
    chat_name: str | None = None,
    parent_id: str | None = None,
    root_id: str | None = None,
    messages: list[dict[str, str | None]] | None = None,
    system_prompt: str | None = None,
) -> str:
    """Build immutable v3 text with the resolved room, topic and sender context.

    Like v1/v2, this is an edit-resend contract: reconstruct from the historical
    metadata, never from the channel's current name or binding. Sender identity
    is the event's open ID, not the owner who originally paired the channel.
    Unknown room names are omitted; a null thread ID means a root/private turn.
    """

    fields: dict[str, Any] = {
        "app_id": app_id,
        "chat_id": chat_id,
        "message_id": message_id,
        "sender_open_id": sender_open_id,
        "chat_type": chat_type,
        "thread_id": thread_id,
    }
    if chat_name is not None:
        fields["chat_name"] = chat_name
    if parent_id is not None:
        fields["parent_id"] = parent_id
    if root_id is not None:
        fields["root_id"] = root_id
    if messages is not None:
        fields["messages"] = messages
    clean_sp = system_prompt.strip() if isinstance(system_prompt, str) else ""
    source = json.dumps(fields, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if clean_sp:
        safe_sp = clean_sp.replace("</feishu_bot_instructions>", "</feishu_bot_instructions_")
        return (
            f"{_FEISHU_PROVIDER_INTRO_V3}{source}\n"
            f"{_FEISHU_OUTPUT_GUIDANCE_V2}\n"
            f"<feishu_bot_instructions>\n{safe_sp}\n</feishu_bot_instructions>\n\n"
            f"{text}"
        )
    return f"{_FEISHU_PROVIDER_INTRO_V3}{source}\n{_FEISHU_OUTPUT_GUIDANCE_V2}\n\n{text}"


def provider_text_for_stored_turn(
    visible_text: str,
    metadata: Mapping[str, Any],
) -> str:
    """Rebuild provider text from immutable metadata on the historical turn."""

    if metadata.get("origin") != "feishu":
        return visible_text
    provider_format = metadata.get("provider_text_format")
    if provider_format not in {
        FEISHU_PROVIDER_TEXT_FORMAT_V1,
        FEISHU_PROVIDER_TEXT_FORMAT_V2,
        FEISHU_PROVIDER_TEXT_FORMAT_V3,
    }:
        raise ValueError("stored Feishu turn has an unsupported provider text format")
    feishu = metadata.get("feishu")
    if not isinstance(feishu, Mapping) or not all(
        isinstance(feishu.get(field), str) and feishu.get(field)
        for field in _FEISHU_REQUIRED_FIELDS
    ):
        raise ValueError("stored Feishu turn metadata is incomplete")
    if provider_format == FEISHU_PROVIDER_TEXT_FORMAT_V3:
        chat_type = feishu.get("chat_type")
        thread_id = feishu.get("thread_id")
        chat_name = feishu.get("chat_name")
        messages = feishu.get("messages")
        system_prompt = feishu.get("system_prompt")
        if (
            chat_type not in ("p2p", "group")
            or "thread_id" not in feishu
            or (thread_id is not None and not isinstance(thread_id, str))
            or (chat_name is not None and not isinstance(chat_name, str))
            or (
                system_prompt is not None
                and (not isinstance(system_prompt, str) or not system_prompt.strip())
            )
            or (
                messages is not None
                and (
                    not isinstance(messages, list)
                    or any(
                        not isinstance(item, dict)
                        or not isinstance(item.get("message_id"), str)
                        or not item["message_id"]
                        or any(
                            item.get(key) is not None and not isinstance(item.get(key), str)
                            for key in ("parent_id", "root_id")
                        )
                        for item in messages
                    )
                )
            )
            or any(
                feishu.get(key) is not None and not isinstance(feishu.get(key), str)
                for key in ("parent_id", "root_id")
            )
        ):
            raise ValueError("stored Feishu turn channel metadata is incomplete")
        return format_feishu_provider_text_v3(
            visible_text,
            app_id=str(feishu["app_id"]),
            chat_id=str(feishu["chat_id"]),
            message_id=str(feishu["message_id"]),
            sender_open_id=str(feishu["sender_open_id"]),
            chat_type=str(chat_type),
            thread_id=thread_id,
            chat_name=chat_name,
            parent_id=feishu.get("parent_id"),
            root_id=feishu.get("root_id"),
            messages=messages,
            system_prompt=system_prompt,
        )
    formatter = (
        format_feishu_provider_text_v1
        if provider_format == FEISHU_PROVIDER_TEXT_FORMAT_V1
        else format_feishu_provider_text_v2
    )
    return formatter(
        visible_text,
        app_id=str(feishu["app_id"]),
        chat_id=str(feishu["chat_id"]),
        message_id=str(feishu["message_id"]),
        sender_open_id=str(feishu["sender_open_id"]),
    )


__all__ = [
    "FEISHU_PROVIDER_TEXT_FORMAT_V1",
    "FEISHU_PROVIDER_TEXT_FORMAT_V2",
    "FEISHU_PROVIDER_TEXT_FORMAT_V3",
    "format_feishu_provider_text_v1",
    "format_feishu_provider_text_v2",
    "format_feishu_provider_text_v3",
    "provider_text_for_stored_turn",
]
