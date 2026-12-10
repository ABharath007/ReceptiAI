"""Pure conversion between persisted conversation events and LangChain messages."""

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
import json
from typing import Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
    message_to_dict,
    messages_from_dict,
)
from pydantic import ValidationError


_CODEC_KEY = "_receptiai_history_codec"
_CODEC_VERSION = 1


class HistoryCodecError(ValueError):
    """Stored conversation events cannot be represented safely as chat history."""


def _row_error(row: Any, reason: str) -> HistoryCodecError:
    return HistoryCodecError(
        f"Conversation event {getattr(row, 'id', 'unknown')} {reason}."
    )


def _event_order_key(row: Any) -> tuple[datetime, int]:
    created_at = getattr(row, "created_at", None)
    if created_at is None:
        normalized_time = datetime.min.replace(tzinfo=timezone.utc)
    elif not isinstance(created_at, datetime):
        raise _row_error(row, "has an invalid creation timestamp")
    elif created_at.tzinfo is None or created_at.utcoffset() is None:
        normalized_time = created_at.replace(tzinfo=timezone.utc)
    else:
        normalized_time = created_at.astimezone(timezone.utc)

    event_id = getattr(row, "id", None)
    if not isinstance(event_id, int) or isinstance(event_id, bool):
        raise _row_error(row, "has no integer event ID")
    return normalized_time, event_id


def _ordered_rows(rows: Iterable[Any]) -> list[Any]:
    sequenced = []
    unsequenced = []
    for row in rows:
        sequence_no = getattr(row, "sequence_no", None)
        if sequence_no is None:
            unsequenced.append(row)
        elif isinstance(sequence_no, int) and not isinstance(sequence_no, bool):
            sequenced.append(row)
        else:
            raise _row_error(row, "has an invalid sequence number")

    sequenced.sort(key=lambda row: (row.sequence_no, _event_order_key(row)[1]))
    unsequenced.sort(key=_event_order_key)

    # Numbered rows remain in sequence order. Legacy rows are placed before
    # the first sequence anchor whose (created_at, id) key is not earlier.
    # The nondecreasing bucket prevents timestamp regressions among numbered
    # anchors from reordering the legacy rows relative to one another.
    buckets: list[list[Any]] = [[] for _ in range(len(sequenced) + 1)]
    previous_bucket = 0
    for legacy_row in unsequenced:
        legacy_key = _event_order_key(legacy_row)
        bucket = next(
            (
                index
                for index, anchor in enumerate(sequenced)
                if _event_order_key(anchor) >= legacy_key
            ),
            len(sequenced),
        )
        bucket = max(bucket, previous_bucket)
        buckets[bucket].append(legacy_row)
        previous_bucket = bucket

    ordered = []
    for index, row in enumerate(sequenced):
        ordered.extend(buckets[index])
        ordered.append(row)
    ordered.extend(buckets[-1])
    return ordered


def _stored_text(content: Any, row: Any | None = None) -> str:
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    try:
        return json.dumps(
            content,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        if row is not None:
            raise _row_error(row, "contains content that is not JSON serializable") from None
        raise HistoryCodecError("Message content is not JSON serializable.") from None


def _needs_snapshot(message: BaseMessage) -> bool:
    if (
        not isinstance(message.content, str)
        or message.additional_kwargs
        or message.response_metadata
        or message.name is not None
        or message.id is not None
    ):
        return True
    if isinstance(message, AIMessage):
        return bool(message.invalid_tool_calls or message.usage_metadata)
    if isinstance(message, ToolMessage):
        return message.artifact is not None
    return False


def _snapshot_event_data(message: BaseMessage) -> dict[str, Any]:
    snapshot = {
        "version": _CODEC_VERSION,
        "message": message_to_dict(message),
    }
    event_data = {_CODEC_KEY: snapshot}
    try:
        json.dumps(event_data, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise HistoryCodecError(
            "Message metadata cannot be represented in the existing JSON event field."
        ) from None
    return event_data


def _valid_name_or_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _normalize_tool_calls(value: Any, row: Any | None = None) -> list[dict[str, Any]]:
    error = (
        (lambda reason: _row_error(row, reason))
        if row is not None
        else (lambda reason: HistoryCodecError(reason))
    )
    if not isinstance(value, list) or not value:
        raise error("has no structured tool calls")

    normalized = []
    seen_ids = set()
    for call in value:
        if not isinstance(call, Mapping):
            raise error("contains a malformed tool call")
        if set(call) - {"id", "name", "args", "type"}:
            raise error("contains unexpected tool-call fields")
        call_id = call.get("id")
        name = call.get("name")
        args = call.get("args")
        if not _valid_name_or_id(call_id) or not _valid_name_or_id(name):
            raise error("contains a tool call without a valid ID or name")
        if not isinstance(args, dict):
            raise error("contains tool arguments that are not an object")
        if "type" in call and call["type"] != "tool_call":
            raise error("contains an unsupported tool-call type")
        try:
            json.dumps(args, allow_nan=False)
        except (TypeError, ValueError):
            raise error("contains non-JSON tool arguments") from None
        if call_id in seen_ids:
            raise error("contains duplicate tool-call IDs")
        seen_ids.add(call_id)
        normalized.append({"id": call_id, "name": name, "args": args})
    return normalized


def encode_messages(
    messages: Iterable[BaseMessage],
    *,
    turn_id: str | None = None,
) -> list[dict[str, Any]]:
    """Encode LangChain messages as append_conversation_event keyword payloads."""
    events = []
    pending_calls: dict[str, tuple[str, str | None]] = {}

    for message in messages:
        if isinstance(message, HumanMessage):
            event_type = "user_message"
            sender = "user"
            calls = None
            tool_call_id = None
            tool_name = None
        elif isinstance(message, AIMessage):
            sender = "assistant"
            calls = (
                _normalize_tool_calls(message.tool_calls)
                if message.tool_calls
                else None
            )
            event_type = "tool_call" if calls else "assistant_message"
            tool_call_id = None
            tool_name = None
        elif isinstance(message, ToolMessage):
            sender = "tool"
            calls = None
            tool_call_id = message.tool_call_id
            tool_name = message.name
            event_type = "tool_error" if message.status == "error" else "tool_result"
            if not _valid_name_or_id(tool_call_id) or not _valid_name_or_id(tool_name):
                raise HistoryCodecError(
                    "Tool messages require a non-empty tool-call ID and tool name."
                )
        else:
            raise HistoryCodecError(
                "Only human, assistant, and tool messages can be encoded as stored events."
            )

        message_text = _stored_text(message.content)
        event_data = (
            _snapshot_event_data(message) if _needs_snapshot(message) else None
        )
        event = {
            "sender": sender,
            "message": message_text,
            "event_type": event_type,
            "tool_calls": calls,
            "event_data": event_data,
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "turn_id": turn_id,
        }

        if event_type == "tool_call":
            for call in calls or ():
                call_id = call["id"]
                if call_id in pending_calls:
                    raise HistoryCodecError("Tool-call IDs must be unique while pending.")
                pending_calls[call_id] = (call["name"], turn_id)
        elif event_type in {"tool_result", "tool_error"}:
            expected = pending_calls.get(tool_call_id)
            if expected is None or expected[0] != tool_name:
                raise HistoryCodecError(
                    "Tool result does not reference a pending call with the same name."
                )
            if (
                expected[1] is not None
                and turn_id is not None
                and expected[1] != turn_id
            ):
                raise HistoryCodecError("Tool result belongs to a different turn.")
            del pending_calls[tool_call_id]

        events.append(event)

    if pending_calls:
        raise HistoryCodecError("History contains tool calls without matching results.")
    return events


def _snapshot_message(row: Any) -> BaseMessage | None:
    event_data = getattr(row, "event_data", None)
    if not isinstance(event_data, Mapping) or _CODEC_KEY not in event_data:
        return None

    envelope = event_data[_CODEC_KEY]
    if (
        not isinstance(envelope, Mapping)
        or envelope.get("version") != _CODEC_VERSION
        or not isinstance(envelope.get("message"), Mapping)
    ):
        raise _row_error(row, "has an unsupported history codec envelope")
    try:
        messages = messages_from_dict([dict(envelope["message"])])
    except (KeyError, TypeError, ValueError, ValidationError):
        raise _row_error(row, "has a malformed serialized message") from None
    if len(messages) != 1 or not isinstance(messages[0], BaseMessage):
        raise _row_error(row, "does not contain one valid serialized message")
    message = messages[0]
    if _stored_text(message.content, row) != row.message:
        raise _row_error(row, "does not match its stored content")
    return message


def _event_metadata(row: Any) -> dict[str, Any]:
    event_data = getattr(row, "event_data", None)
    if event_data is None or (
        isinstance(event_data, Mapping) and _CODEC_KEY in event_data
    ):
        return {}
    return {"conversation_event_data": event_data}


def _require_sender(row: Any, expected: str) -> None:
    sender = getattr(row, "sender", None)
    if not isinstance(sender, str) or sender.casefold() != expected:
        raise _row_error(row, f"has an invalid sender for {row.event_type}")


def _validate_no_tool_fields(row: Any) -> None:
    if (
        getattr(row, "tool_calls", None)
        or getattr(row, "tool_call_id", None) is not None
        or getattr(row, "tool_name", None) is not None
    ):
        raise _row_error(row, "has tool metadata inconsistent with its event type")


def _decode_snapshot(
    row: Any,
    *,
    expected_class: type[BaseMessage],
) -> BaseMessage | None:
    message = _snapshot_message(row)
    if message is not None and not isinstance(message, expected_class):
        raise _row_error(row, "has a serialized message inconsistent with its event type")
    return message


def decode_history(rows: Iterable[Any]) -> list[BaseMessage]:
    """Decode stored events without mutating rows or reconstructing system prompts."""
    ordered_rows = _ordered_rows(rows)
    decoded: list[BaseMessage] = []
    pending_calls: dict[str, tuple[str, str | None]] = {}

    for row in ordered_rows:
        event_type = getattr(row, "event_type", None) or "legacy_message"
        message_text = getattr(row, "message", None)
        if not isinstance(message_text, str):
            raise _row_error(row, "has non-text stored content")

        if event_type == "user_message":
            _require_sender(row, "user")
            _validate_no_tool_fields(row)
            message = _decode_snapshot(row, expected_class=HumanMessage)
            decoded.append(
                message
                or HumanMessage(
                    content=message_text,
                    response_metadata=_event_metadata(row),
                )
            )
        elif event_type == "assistant_message":
            _require_sender(row, "assistant")
            _validate_no_tool_fields(row)
            message = _decode_snapshot(row, expected_class=AIMessage)
            if message is not None and message.tool_calls:
                raise _row_error(row, "contains tool calls outside a tool-call event")
            decoded.append(
                message
                or AIMessage(
                    content=message_text,
                    response_metadata=_event_metadata(row),
                )
            )
        elif event_type == "tool_call":
            _require_sender(row, "assistant")
            calls = _normalize_tool_calls(getattr(row, "tool_calls", None), row)
            if len(calls) == 1:
                if (
                    getattr(row, "tool_call_id", None) not in (None, calls[0]["id"])
                    or getattr(row, "tool_name", None) not in (None, calls[0]["name"])
                ):
                    raise _row_error(row, "has conflicting tool-call metadata")
            elif (
                getattr(row, "tool_call_id", None) is not None
                or getattr(row, "tool_name", None) is not None
            ):
                raise _row_error(row, "has ambiguous top-level tool-call metadata")

            message = _decode_snapshot(row, expected_class=AIMessage)
            if message is None:
                message = AIMessage(
                    content=message_text,
                    tool_calls=calls,
                    response_metadata=_event_metadata(row),
                )
            elif _normalize_tool_calls(message.tool_calls, row) != calls:
                raise _row_error(row, "has serialized tool calls inconsistent with its columns")

            for call in calls:
                call_id = call["id"]
                if call_id in pending_calls:
                    raise _row_error(row, "reuses a pending tool-call ID")
                pending_calls[call_id] = (call["name"], getattr(row, "turn_id", None))
            decoded.append(message)
        elif event_type in {"tool_result", "tool_error"}:
            _require_sender(row, "tool")
            tool_call_id = getattr(row, "tool_call_id", None)
            tool_name = getattr(row, "tool_name", None)
            if not _valid_name_or_id(tool_call_id) or not _valid_name_or_id(tool_name):
                raise _row_error(row, "has a tool result without a valid ID or name")
            if getattr(row, "tool_calls", None):
                raise _row_error(row, "contains tool calls on a tool result")

            expected = pending_calls.get(tool_call_id)
            if expected is None or expected[0] != tool_name:
                raise _row_error(row, "has an orphaned or mismatched tool result")
            row_turn_id = getattr(row, "turn_id", None)
            if (
                expected[1] is not None
                and row_turn_id is not None
                and expected[1] != row_turn_id
            ):
                raise _row_error(row, "has a tool result from a different turn")

            message = _decode_snapshot(row, expected_class=ToolMessage)
            status = "error" if event_type == "tool_error" else "success"
            if message is None:
                event_data = getattr(row, "event_data", None)
                message = ToolMessage(
                    content=message_text,
                    tool_call_id=tool_call_id,
                    name=tool_name,
                    status=status,
                    artifact=event_data,
                )
            elif (
                message.tool_call_id != tool_call_id
                or message.name != tool_name
                or message.status != status
            ):
                raise _row_error(row, "has serialized tool-result metadata inconsistent with its columns")

            del pending_calls[tool_call_id]
            decoded.append(message)
        elif event_type == "legacy_message":
            sender = getattr(row, "sender", None)
            normalized_sender = sender.casefold() if isinstance(sender, str) else ""
            metadata = {"legacy_sender": sender}
            if getattr(row, "tool_calls", None) is not None:
                metadata["legacy_tool_calls"] = row.tool_calls
            if getattr(row, "tool_call_id", None) is not None:
                metadata["legacy_tool_call_id"] = row.tool_call_id
            if getattr(row, "tool_name", None) is not None:
                metadata["legacy_tool_name"] = row.tool_name
            if getattr(row, "event_data", None) is not None:
                metadata["legacy_event_data"] = row.event_data

            if normalized_sender == "assistant":
                decoded.append(
                    AIMessage(content=message_text, additional_kwargs=metadata)
                )
            else:
                decoded.append(
                    HumanMessage(content=message_text, additional_kwargs=metadata)
                )
        else:
            raise _row_error(row, "has an unsupported event type")

    if pending_calls:
        raise HistoryCodecError("History contains tool calls without matching results.")
    return decoded
