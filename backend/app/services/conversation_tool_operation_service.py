import hashlib
import json
import logging
import re
from dataclasses import replace
from datetime import date, datetime, time, timezone
from typing import Any, Callable
from uuid import uuid4

from fastapi import HTTPException
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.ai.context_manager import get_context, reset_context, set_context
from app.models.appointment import Appointment
from app.models.appointment_service import AppointmentService
from app.models.customer import Customer
from app.models.resource_service import ResourceService
from app.models.service import Service
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.ticket import Ticket
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.services.business_operation_canonicalization import (
    canonicalize_business_operation,
)
from app.services.conversation_service import append_conversation_event_in_transaction
from app.services.conversation_turn_service import (
    ConversationTurnClaim,
    _database_now,
    _lock_session_and_turn,
)


logger = logging.getLogger(__name__)
_SAFE_ARGUMENT_FIELDS = {
    "search_business_knowledge": set(),
    "find_available_slots": {"resource_id", "service_id"},
    "find_available_days": {"resource_id", "service_id"},
    "book_appointment": {"resource_id", "service_id"},
    "find_resources_by_service": {"service_id"},
    "find_services_by_resource": {"resource_id"},
    "find_resource_by_name": set(),
    "find_service_by_name": set(),
    "find_customer_by_phone": set(),
    "create_customer": set(),
    "list_my_appointments": set(),
    "cancel_my_appointment": {"appointment_id"},
    "reschedule_my_appointment": {"appointment_id"},
    "raise_ticket": {"appointment_id", "priority"},
    "close_ticket": {"ticket_id"},
    "list_my_open_tickets": set(),
}
_ENTITY_TYPES = {
    "book_appointment": "appointment",
    "cancel_my_appointment": "appointment",
    "reschedule_my_appointment": "appointment",
    "create_customer": "customer",
    "raise_ticket": "ticket",
    "close_ticket": "ticket",
}
# Tools that can mutate authoritative business state. They require
# reconciliation against business state before an uncertain operation
# can be resolved.
_BUSINESS_MUTATING_TOOLS = frozenset(_ENTITY_TYPES)
# Explicit allowlist of registered tools that cannot mutate business
# state. Any tool NOT listed here — including tools registered in the
# future — is treated as mutating so uncertain operations stay
# protected until reconciled or manually resolved.
_READ_ONLY_TOOLS = frozenset(
    {
        "search_business_knowledge",
        "find_available_slots",
        "find_available_days",
        "find_resources_by_service",
        "find_services_by_resource",
        "find_resource_by_name",
        "find_service_by_name",
        "list_my_appointments",
        "list_my_open_tickets",
    }
)
_SAFE_ERROR_CODE = re.compile(r"[a-z0-9_]{1,64}\Z")


class _ToolExecutionFailed(Exception):
    def __init__(self, result: ToolMessage) -> None:
        self.result = result



def _lock_and_validate_ownership(
    db: Session,
    claim: ConversationTurnClaim,
) -> tuple[ConversationSession, ConversationTurn, datetime]:
    active_session, turn = _lock_session_and_turn(db, claim)
    now = _database_now(db)
    lease_expires = turn.lease_expires_at
    if lease_expires is not None and lease_expires.tzinfo is None:
        lease_expires = lease_expires.replace(tzinfo=timezone.utc)
    session_expires = active_session.expires_at
    if session_expires is not None and session_expires.tzinfo is None:
        session_expires = session_expires.replace(tzinfo=timezone.utc)

    if (
        active_session.status != "active"
        or session_expires is None
        or session_expires <= now
        or turn.status != "running"
        or turn.fencing_token != claim.fencing_token
        or lease_expires is None
        or lease_expires <= now
    ):
        raise HTTPException(status_code=409, detail="Turn ownership is no longer valid.")
    return active_session, turn, now


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Tool arguments are not valid JSON.") from exc


def _redact_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    safe_fields = _SAFE_ARGUMENT_FIELDS.get(tool_name)
    if safe_fields is None:
        return {}

    safe_arguments = {}
    for key, value in arguments.items():
        normalized_key = key.casefold()
        if normalized_key not in safe_fields:
            continue
        if normalized_key.endswith("_id") and type(value) is int and value > 0:
            safe_arguments[key] = value
        elif (
            normalized_key == "priority"
            and isinstance(value, str)
            and value.upper() in {"LOW", "MEDIUM", "HIGH"}
        ):
            safe_arguments[key] = value.upper()
    return safe_arguments


def _call_refs(operation: ConversationToolOperation) -> list[dict[str, Any]]:
    refs = operation.tool_call_refs
    if isinstance(refs, list) and refs:
        return [ref for ref in refs if isinstance(ref, dict)]
    if operation.tool_call_id:
        return [
            {
                "tool_call_id": operation.tool_call_id,
                "argument_hash": operation.argument_hash,
                "operation_key": operation.operation_key,
            }
        ]
    return []


def _ref_for_call(
    operation: ConversationToolOperation,
    tool_call_id: str,
) -> dict[str, Any] | None:
    for ref in _call_refs(operation):
        if ref.get("tool_call_id") == tool_call_id:
            return ref
    return None


def _append_call_ref(
    operation: ConversationToolOperation,
    *,
    tool_call_id: str,
    argument_hash: str,
    operation_key: str,
) -> None:
    refs = _call_refs(operation)
    if any(ref.get("tool_call_id") == tool_call_id for ref in refs):
        return
    refs.append(
        {
            "tool_call_id": tool_call_id,
            "argument_hash": argument_hash,
            "operation_key": operation_key,
        }
    )
    operation.tool_call_refs = refs


def _operation_for_call(
    db: Session,
    *,
    turn_id: str,
    tool_call_id: str,
) -> ConversationToolOperation | None:
    operation = db.scalar(
        select(ConversationToolOperation)
        .where(
            ConversationToolOperation.turn_id == turn_id,
            ConversationToolOperation.tool_call_id == tool_call_id,
        )
        .with_for_update()
    )
    if operation is not None:
        return operation
    operations = db.scalars(
        select(ConversationToolOperation)
        .where(ConversationToolOperation.turn_id == turn_id)
        .with_for_update()
    ).all()
    for candidate in operations:
        if _ref_for_call(candidate, tool_call_id) is not None:
            return candidate
    return None


def _business_operation_key(tool_name: str, canonical_request: dict | None) -> str | None:
    if canonical_request is None:
        return None
    fingerprint = canonical_request.get("fingerprint")
    if not isinstance(fingerprint, dict):
        return None
    return hashlib.sha256(
        f"v1\0{tool_name}\0{_canonical_json(fingerprint)}".encode("utf-8")
    ).hexdigest()


def _validate_operation_call(
    operation: ConversationToolOperation,
    *,
    tool_name: str,
    argument_hash: str,
    operation_key: str,
    tool_call_id: str,
) -> None:
    if operation.tool_name != tool_name:
        raise HTTPException(
            status_code=409,
            detail="Tool operation does not match its durable claim.",
        )
    ref = _ref_for_call(operation, tool_call_id)
    if ref is not None:
        if (
            ref.get("argument_hash") != argument_hash
            or ref.get("operation_key") != operation_key
        ):
            raise HTTPException(
                status_code=409,
                detail="A tool-call ID was reused with different content.",
            )
        return
    if operation.tool_call_id == tool_call_id:
        if operation.argument_hash != argument_hash:
            raise HTTPException(
                status_code=409,
                detail="A tool-call ID was reused with different content.",
            )
        return
    if operation.argument_hash != argument_hash:
        raise HTTPException(
            status_code=409,
            detail="Tool operation does not match its durable claim.",
        )


def _tool_calls(message: AIMessage) -> list[dict[str, Any]]:
    calls = message.tool_calls
    if not isinstance(calls, list) or not calls:
        return []
    normalized = []
    for call in calls:
        if not isinstance(call, dict):
            raise HTTPException(status_code=422, detail="Malformed AI tool call.")
        name = call.get("name")
        arguments = call.get("args")
        call_id = call.get("id")
        if not isinstance(name, str) or not name or not isinstance(arguments, dict):
            raise HTTPException(status_code=422, detail="Malformed AI tool call.")
        if not isinstance(call_id, str) or not call_id or len(call_id) > 255:
            raise HTTPException(status_code=422, detail="AI tool call has no valid ID.")
        normalized.append(
            {
                "id": call_id,
                "name": name,
                "args": arguments,
                "type": "tool_call",
            }
        )
    if len({call["id"] for call in normalized}) != len(normalized):
        raise HTTPException(status_code=422, detail="AI tool call IDs must be unique.")
    return normalized


def _assistant_message_text(message: AIMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") not in {"text", "output_text"}:
                continue
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
        return "".join(parts)
    return ""


def persist_tool_call_batch(
    db: Session,
    claim: ConversationTurnClaim,
    message: AIMessage,
) -> None:
    calls = _tool_calls(message)
    if not calls:
        return
    try:
        with db.begin():
            active_session, _, _ = _lock_and_validate_ownership(db, claim)
            operation_refs = []
            for call in calls:
                argument_hash = hashlib.sha256(
                    _canonical_json(call["args"]).encode("utf-8")
                ).hexdigest()
                operation_key = hashlib.sha256(
                    f"{call['name']}\0{argument_hash}".encode("utf-8")
                ).hexdigest()
                canonical_request = canonicalize_business_operation(
                    db,
                    business_id=claim.business_id,
                    session_id=claim.session_id,
                    tool_name=call["name"],
                    arguments=call["args"],
                )
                business_operation_key = _business_operation_key(
                    call["name"],
                    canonical_request,
                )

                existing = _operation_for_call(
                    db,
                    turn_id=claim.turn_id,
                    tool_call_id=call["id"],
                )
                if existing is not None:
                    _validate_operation_call(
                        existing,
                        tool_name=call["name"],
                        argument_hash=argument_hash,
                        operation_key=operation_key,
                        tool_call_id=call["id"],
                    )
                else:
                    existing = db.scalar(
                        select(ConversationToolOperation)
                        .where(
                            ConversationToolOperation.turn_id == claim.turn_id,
                            ConversationToolOperation.operation_key == operation_key,
                        )
                        .with_for_update()
                    )
                    if existing is not None and (
                        existing.tool_name != call["name"]
                        or existing.argument_hash != argument_hash
                    ):
                        raise HTTPException(
                            status_code=409,
                            detail="A tool-call ID was reused with different content.",
                        )
                    if existing is None and business_operation_key is not None:
                        existing = db.scalar(
                            select(ConversationToolOperation)
                            .where(
                                ConversationToolOperation.turn_id == claim.turn_id,
                                ConversationToolOperation.business_operation_key
                                == business_operation_key,
                            )
                            .with_for_update()
                        )
                        if existing is not None and existing.tool_name != call["name"]:
                            raise HTTPException(
                                status_code=409,
                                detail="A tool-call ID was reused with different content.",
                            )

                if existing is not None:
                    _append_call_ref(
                        existing,
                        tool_call_id=call["id"],
                        argument_hash=argument_hash,
                        operation_key=operation_key,
                    )
                    operation_refs.append(
                        {"tool_call_id": call["id"], "operation_id": existing.id}
                    )
                    continue

                operation_id = str(uuid4())
                db.add(
                    ConversationToolOperation(
                        id=operation_id,
                        business_id=claim.business_id,
                        session_id=claim.session_id,
                        turn_id=claim.turn_id,
                        operation_key=operation_key,
                        tool_call_id=call["id"],
                        tool_name=call["name"],
                        argument_hash=argument_hash,
                        claim_fencing_token=claim.fencing_token,
                        attempt_count=0,
                        status="pending",
                        business_operation_key=business_operation_key,
                        canonical_request=canonical_request,
                        result_snapshot=None,
                        tool_call_refs=[
                            {
                                "tool_call_id": call["id"],
                                "argument_hash": argument_hash,
                                "operation_key": operation_key,
                            }
                        ],
                        created_at=_database_now(db),
                        updated_at=_database_now(db),
                    )
                )
                operation_refs.append(
                    {"tool_call_id": call["id"], "operation_id": operation_id}
                )

            db.flush()
            safe_calls = [
                {
                    **call,
                    "args": _redact_arguments(call["name"], call["args"]),
                }
                for call in calls
            ]
            batch_hash = hashlib.sha256(
                "\0".join(call["id"] for call in calls).encode("utf-8")
            ).hexdigest()
            append_conversation_event_in_transaction(
                db,
                business_id=claim.business_id,
                session_id=active_session.id,
                sender="assistant",
                message=_assistant_message_text(message),
                event_type="tool_call",
                tool_calls=safe_calls,
                event_data={
                    "tool_operations": operation_refs,
                    "fencing_token": claim.fencing_token,
                },
                turn_id=claim.turn_id,
                idempotency_key=f"turn:{claim.turn_id}:tool-calls:{batch_hash}",
            )
    except HTTPException:
        raise


def _parse_tool_output(content: Any) -> dict[str, Any]:
    if isinstance(content, dict):
        return content
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _safe_tool_content(*, succeeded: bool, error_code: str | None = None) -> str:
    payload: dict[str, Any] = {
        "success": succeeded,
        "message": "Tool operation completed." if succeeded else "Tool operation failed.",
    }
    if error_code and _SAFE_ERROR_CODE.fullmatch(error_code):
        payload["error_code"] = error_code
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


_APPOINTMENT_HISTORY_FIELDS = (
    "appointment_id",
    "resource_id",
    "service_id",
    "appointment_date",
    "start_time",
    "end_time",
    "status",
)
_TICKET_HISTORY_FIELDS = (
    "ticket_id",
    "appointment_id",
    "subject",
    "status",
    "priority",
    "created_at",
)
_RESOURCE_HISTORY_FIELDS = (
    "resource_id",
    "name",
    "resource_type",
    "bio",
    "experience_years",
    "is_active",
)
_SERVICE_HISTORY_FIELDS = (
    "service_id",
    "name",
    "description",
    "duration_minutes",
    "price",
    "is_active",
)
_KNOWLEDGE_HISTORY_FIELDS = (
    "knowledge_id",
    "category",
    "title",
    "content",
)
_SLOT_HISTORY_FIELDS = (
    "resource_id",
    "service_id",
    "appointment_date",
    "weekday",
    "available",
    "slots",
)
_DAY_HISTORY_FIELDS = (
    "resource_id",
    "service_id",
    "start_date",
    "end_date",
    "preferred_time",
    "available_days",
)


def _pick_fields(data: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: data[key] for key in fields if key in data}


def _project_history_list(
    value: Any,
    fields: tuple[str, ...],
) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        _pick_fields(item, fields)
        for item in value
        if isinstance(item, dict)
    ]


def _history_tool_data(tool_name: str, data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    if tool_name in {
        "book_appointment",
        "cancel_my_appointment",
        "reschedule_my_appointment",
    }:
        return _pick_fields(data, _APPOINTMENT_HISTORY_FIELDS)
    if tool_name == "list_my_appointments":
        return {
            "appointments": _project_history_list(
                data.get("appointments"), _APPOINTMENT_HISTORY_FIELDS
            )
        }
    if tool_name in {"raise_ticket", "close_ticket"}:
        return _pick_fields(data, _TICKET_HISTORY_FIELDS)
    if tool_name in {"list_my_open_tickets", "list_open_tickets"}:
        return {
            "tickets": _project_history_list(
                data.get("tickets"), _TICKET_HISTORY_FIELDS
            )
        }
    if tool_name == "find_available_slots":
        return _pick_fields(data, _SLOT_HISTORY_FIELDS)
    if tool_name == "find_available_days":
        return _pick_fields(data, _DAY_HISTORY_FIELDS)
    if tool_name == "find_resources_by_service":
        return {
            "service_id": data.get("service_id"),
            "resources": _project_history_list(
                data.get("resources"), _RESOURCE_HISTORY_FIELDS
            ),
        }
    if tool_name == "find_services_by_resource":
        return {
            "resource_id": data.get("resource_id"),
            "services": _project_history_list(
                data.get("services"), _SERVICE_HISTORY_FIELDS
            ),
        }
    if tool_name == "find_resource_by_name":
        return _pick_fields(data, _RESOURCE_HISTORY_FIELDS)
    if tool_name == "find_service_by_name":
        return _pick_fields(data, _SERVICE_HISTORY_FIELDS)
    if tool_name == "search_business_knowledge":
        results = data.get("results")
        projected = []
        if isinstance(results, list):
            for item in results[:10]:
                if not isinstance(item, dict):
                    continue
                entry = _pick_fields(item, _KNOWLEDGE_HISTORY_FIELDS)
                content = entry.get("content")
                if isinstance(content, str) and len(content) > 500:
                    entry["content"] = content[:500]
                projected.append(entry)
        return {"results": projected}
    return None


def _history_tool_content(
    tool_name: str,
    output: Any,
    *,
    succeeded: bool,
    error_code: str | None = None,
    canonical_args: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {"success": succeeded}
    if succeeded and isinstance(output, dict):
        message = output.get("message")
        if isinstance(message, str) and message:
            payload["message"] = message
        data = _history_tool_data(tool_name, output.get("data"))
        if data is not None:
            if (
                tool_name == "book_appointment"
                and "service_id" not in data
                and isinstance(canonical_args, dict)
            ):
                service_id = canonical_args.get("service_id")
                if (
                    type(service_id) is int
                    and service_id > 0
                ):
                    data["service_id"] = service_id
            payload["data"] = data
    else:
        payload["message"] = "Tool operation failed."
    if succeeded and "message" not in payload:
        payload["message"] = "Tool operation completed."
    if error_code and _SAFE_ERROR_CODE.fullmatch(error_code):
        payload["error_code"] = error_code
    return _canonical_json(payload)


def _stored_tool_message(
    db: Session,
    operation: ConversationToolOperation,
    tool_call_id: str,
) -> ToolMessage | None:
    event = db.scalar(
        select(ConversationMessage)
        .where(
            ConversationMessage.tool_operation_id == operation.id,
            ConversationMessage.tool_call_id == tool_call_id,
        )
        .order_by(ConversationMessage.sequence_no.desc())
        .limit(1)
    )
    if event is None:
        return None
    content = event.message
    legacy_stub = _safe_tool_content(
        succeeded=event.event_type != "tool_error",
        error_code=operation.error_code,
    )
    if content == legacy_stub and isinstance(operation.result_snapshot, dict):
        content = _canonical_json(operation.result_snapshot)
    return ToolMessage(
        content=content,
        tool_call_id=event.tool_call_id or tool_call_id,
        name=event.tool_name or operation.tool_name,
        status="error" if event.event_type == "tool_error" else "success",
    )


def _operation_entity_reference(
    tool_name: str,
    output: dict[str, Any],
) -> tuple[str | None, str | None]:
    entity_type = _ENTITY_TYPES.get(tool_name)
    if entity_type is None:
        return None, None
    data = output.get("data")
    if not isinstance(data, dict):
        return None, None
    entity_id = data.get(f"{entity_type}_id") or data.get("id")
    if entity_id is None:
        return None, None
    return entity_type, str(entity_id)[:64]


def _stored_text_hash(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    return hashlib.sha256(value.strip().encode("utf-8")).hexdigest()


def _canonical_request_args(operation: ConversationToolOperation) -> dict[str, Any]:
    canonical_request = operation.canonical_request
    if not isinstance(canonical_request, dict):
        return {}
    request = canonical_request.get("request")
    if not isinstance(request, dict):
        return {}
    args = request.get("args")
    return args if isinstance(args, dict) else {}


def _canonical_expected(operation: ConversationToolOperation) -> dict[str, Any]:
    canonical_request = operation.canonical_request
    if not isinstance(canonical_request, dict):
        return {}
    request = canonical_request.get("request")
    if not isinstance(request, dict):
        return {}
    expected = request.get("expected")
    return expected if isinstance(expected, dict) else {}


def _parse_iso_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_iso_time(value: Any) -> time | None:
    if not isinstance(value, str):
        return None
    try:
        return time.fromisoformat(value)
    except ValueError:
        return None


def _entity_id(operation: ConversationToolOperation) -> int | None:
    if operation.result_entity_id is None:
        return None
    try:
        return int(operation.result_entity_id)
    except (TypeError, ValueError):
        return None


def _verified_session_customer_id(
    session: ConversationSession,
    operation: ConversationToolOperation,
) -> int | None:
    if (
        session.id != operation.session_id
        or session.business_id != operation.business_id
        or session.customer_id is None
        or session.customer_verified_at is None
        or not session.verified_phone_hash
    ):
        return None
    return session.customer_id


def _load_appointment(
    db: Session,
    operation: ConversationToolOperation,
) -> Appointment | None:
    entity_id = _entity_id(operation)
    if entity_id is None:
        return None
    return db.scalar(
        select(Appointment)
        .where(
            Appointment.id == entity_id,
            Appointment.business_id == operation.business_id,
        )
        .with_for_update()
    )


def _load_ticket(
    db: Session,
    operation: ConversationToolOperation,
) -> Ticket | None:
    entity_id = _entity_id(operation)
    if entity_id is None:
        return None
    return db.scalar(
        select(Ticket)
        .where(
            Ticket.id == entity_id,
            Ticket.business_id == operation.business_id,
        )
        .with_for_update()
    )


def _load_customer(
    db: Session,
    operation: ConversationToolOperation,
    customer_id: int,
) -> Customer | None:
    return db.scalar(
        select(Customer)
        .where(
            Customer.id == customer_id,
            Customer.business_id == operation.business_id,
        )
        .with_for_update()
    )


def _snapshot_payload(
    tool_name: str,
    entity: Any,
    operation: ConversationToolOperation,
) -> dict[str, Any]:
    if isinstance(entity, Appointment):
        data = {
            "appointment_id": entity.id,
            "business_id": entity.business_id,
            "customer_id": entity.customer_id,
            "resource_id": entity.resource_id,
            "appointment_date": entity.appointment_date.isoformat(),
            "start_time": entity.start_time.isoformat(),
            "end_time": entity.end_time.isoformat(),
            "status": entity.status,
        }
        if tool_name == "book_appointment":
            service_id = _canonical_request_args(operation).get("service_id")
            if service_id is not None:
                data["service_id"] = service_id
        messages = {
            "book_appointment": "Appointment booked successfully.",
            "cancel_my_appointment": "Appointment cancelled successfully.",
            "reschedule_my_appointment": "Appointment rescheduled successfully.",
        }
        return {
            "success": True,
            "message": messages.get(tool_name, "Appointment operation completed."),
            "data": data,
        }

    if isinstance(entity, Ticket):
        return {
            "success": True,
            "message": (
                "Ticket closed successfully."
                if tool_name == "close_ticket"
                else "Support ticket created successfully."
            ),
            "data": {
                "ticket_id": entity.id,
                "customer_id": entity.customer_id,
                "appointment_id": entity.appointment_id,
                "status": entity.status,
                "priority": entity.priority,
            },
        }

    if isinstance(entity, Customer):
        return {
            "success": True,
            "message": "Customer profile is ready for the requested operation.",
            "data": {"customer_id": entity.id},
        }

    return {"success": True, "message": "Tool operation completed.", "data": {}}


def _operation_result_snapshot(
    *,
    tool_name: str,
    output: dict[str, Any],
    operation: ConversationToolOperation,
    operation_context: Any,
) -> dict[str, Any] | None:
    entity_type, entity_id = _operation_entity_reference(tool_name, output)
    if tool_name == "create_customer":
        customer_id = operation_context.customer_id
        if customer_id is None and entity_id is not None:
            try:
                customer_id = int(entity_id)
            except (TypeError, ValueError):
                customer_id = None
        if customer_id is None:
            return None
        return {
            "success": True,
            "message": "Customer profile is ready for the requested operation.",
            "data": {"customer_id": customer_id},
        }

    data = output.get("data")
    if not isinstance(data, dict):
        return None

    if entity_type == "appointment":
        snapshot_data = {
            key: data.get(key)
            for key in (
                "appointment_id",
                "id",
                "business_id",
                "customer_id",
                "resource_id",
                "appointment_date",
                "start_time",
                "end_time",
                "status",
            )
            if data.get(key) is not None
        }
        if "appointment_id" not in snapshot_data and "id" in snapshot_data:
            snapshot_data["appointment_id"] = snapshot_data.pop("id")
        if tool_name == "book_appointment":
            service_id = _canonical_request_args(operation).get("service_id")
            if service_id is not None:
                snapshot_data["service_id"] = service_id
        messages = {
            "book_appointment": "Appointment booked successfully.",
            "cancel_my_appointment": "Appointment cancelled successfully.",
            "reschedule_my_appointment": "Appointment rescheduled successfully.",
        }
        return {
            "success": True,
            "message": messages.get(tool_name, "Appointment operation completed."),
            "data": snapshot_data,
        }

    if entity_type == "ticket":
        snapshot_data = {
            key: data.get(key)
            for key in (
                "ticket_id",
                "id",
                "customer_id",
                "appointment_id",
                "status",
                "priority",
            )
            if data.get(key) is not None
        }
        if "ticket_id" not in snapshot_data and "id" in snapshot_data:
            snapshot_data["ticket_id"] = snapshot_data.pop("id")
        return {
            "success": True,
            "message": (
                "Ticket closed successfully."
                if tool_name == "close_ticket"
                else "Support ticket created successfully."
            ),
            "data": snapshot_data,
        }

    return None


def _booking_service_linkage_exists(
    db: Session,
    operation: ConversationToolOperation,
    appointment: Appointment,
    service_id: int,
) -> bool:
    service_exists = db.scalar(
        select(Service.id).where(
            Service.id == service_id,
            Service.business_id == operation.business_id,
        )
    )
    if service_exists is None:
        return False

    # New bookings persist an explicit appointment_services link; verify it.
    linked_service_ids = db.scalars(
        select(AppointmentService.service_id).where(
            AppointmentService.appointment_id == appointment.id
        )
    ).all()
    if linked_service_ids:
        return service_id in linked_service_ids

    # Legacy appointments have no appointment_services rows; fall back to
    # the resource_services capability check rather than fabricating links.
    return (
        db.scalar(
            select(ResourceService.id).where(
                ResourceService.resource_id == appointment.resource_id,
                ResourceService.service_id == service_id,
            )
        )
        is not None
    )


def _reconcile_create_customer(
    db: Session,
    operation: ConversationToolOperation,
    session: ConversationSession,
) -> tuple[str, str, dict[str, Any]] | None:
    args = _canonical_request_args(operation)
    customer_id = _entity_id(operation)
    if customer_id is None:
        if (
            operation.result_entity_type == "customer"
            or operation.result_entity_id is not None
        ):
            return None
        customer_id = session.customer_id
    else:
        if operation.result_entity_type != "customer":
            return None

    if (
        session.id != operation.session_id
        or session.business_id != operation.business_id
        or session.customer_id != customer_id
        or session.customer_verified_at is None
        or not session.verified_phone_hash
    ):
        return None

    customer = _load_customer(db, operation, customer_id)
    if customer is None:
        return None
    phone_hash = args.get("phone_sha256")
    if phone_hash is not None and _stored_text_hash(customer.phone) != phone_hash:
        return None
    return (
        "customer",
        str(customer.id),
        _snapshot_payload("create_customer", customer, operation),
    )


def _reconcile_book_appointment(
    db: Session,
    operation: ConversationToolOperation,
    session: ConversationSession,
) -> tuple[str, str, dict[str, Any]] | None:
    if operation.result_entity_type != "appointment":
        return None
    args = _canonical_request_args(operation)
    expected = _canonical_expected(operation)
    appointment = _load_appointment(db, operation)
    customer_id = _verified_session_customer_id(session, operation)
    if appointment is None or customer_id is None:
        return None

    appointment_date = _parse_iso_date(args.get("appointment_date"))
    start_time = _parse_iso_time(args.get("start_time"))
    end_time = _parse_iso_time(expected.get("end_time"))
    service_id = args.get("service_id")
    if (
        appointment.customer_id != customer_id
        or appointment.status != "BOOKED"
        or appointment.resource_id != args.get("resource_id")
        or appointment_date is None
        or appointment.appointment_date != appointment_date
        or start_time is None
        or appointment.start_time != start_time
        or end_time is None
        or appointment.end_time != end_time
        or not isinstance(service_id, int)
        or not _booking_service_linkage_exists(db, operation, appointment, service_id)
    ):
        return None
    if _stored_text_hash(appointment.special_notes) != args.get("special_notes_sha256"):
        return None
    return (
        "appointment",
        str(appointment.id),
        _snapshot_payload("book_appointment", appointment, operation),
    )


def _reconcile_cancel_appointment(
    db: Session,
    operation: ConversationToolOperation,
    session: ConversationSession,
) -> tuple[str, str, dict[str, Any]] | None:
    if operation.result_entity_type != "appointment":
        return None
    args = _canonical_request_args(operation)
    appointment = _load_appointment(db, operation)
    customer_id = _verified_session_customer_id(session, operation)
    if (
        appointment is None
        or customer_id is None
        or appointment.customer_id != customer_id
        or appointment.id != args.get("appointment_id")
        or appointment.status != "CANCELLED"
    ):
        return None
    return (
        "appointment",
        str(appointment.id),
        _snapshot_payload("cancel_my_appointment", appointment, operation),
    )


def _reconcile_reschedule_appointment(
    db: Session,
    operation: ConversationToolOperation,
    session: ConversationSession,
) -> tuple[str, str, dict[str, Any]] | None:
    if operation.result_entity_type != "appointment":
        return None
    args = _canonical_request_args(operation)
    expected = _canonical_expected(operation)
    appointment = _load_appointment(db, operation)
    customer_id = _verified_session_customer_id(session, operation)
    new_date = _parse_iso_date(args.get("new_date"))
    new_start = _parse_iso_time(args.get("new_start_time"))
    new_end = _parse_iso_time(expected.get("new_end_time"))
    if (
        appointment is None
        or customer_id is None
        or appointment.customer_id != customer_id
        or appointment.id != args.get("appointment_id")
        or appointment.status != "BOOKED"
        or new_date is None
        or appointment.appointment_date != new_date
        or new_start is None
        or appointment.start_time != new_start
        or new_end is None
        or appointment.end_time != new_end
    ):
        return None
    return (
        "appointment",
        str(appointment.id),
        _snapshot_payload("reschedule_my_appointment", appointment, operation),
    )


def _reconcile_raise_ticket(
    db: Session,
    operation: ConversationToolOperation,
    session: ConversationSession,
) -> tuple[str, str, dict[str, Any]] | None:
    if operation.result_entity_type != "ticket":
        return None
    args = _canonical_request_args(operation)
    ticket = _load_ticket(db, operation)
    customer_id = _verified_session_customer_id(session, operation)
    if (
        ticket is None
        or customer_id is None
        or ticket.customer_id != customer_id
        or ticket.appointment_id != args.get("appointment_id")
        or ticket.priority != args.get("priority")
        or _stored_text_hash(ticket.subject) != args.get("subject_sha256")
        or _stored_text_hash(ticket.description) != args.get("description_sha256")
    ):
        return None
    return (
        "ticket",
        str(ticket.id),
        _snapshot_payload("raise_ticket", ticket, operation),
    )


def _reconcile_close_ticket(
    db: Session,
    operation: ConversationToolOperation,
) -> tuple[str, str, dict[str, Any]] | None:
    if operation.result_entity_type != "ticket":
        return None
    args = _canonical_request_args(operation)
    ticket = _load_ticket(db, operation)
    if (
        ticket is None
        or ticket.id != args.get("ticket_id")
        or ticket.status != "CLOSED"
    ):
        return None
    return (
        "ticket",
        str(ticket.id),
        _snapshot_payload("close_ticket", ticket, operation),
    )


def _reconcile_uncertain_operation(
    db: Session,
    operation: ConversationToolOperation,
    session: ConversationSession,
) -> tuple[str, str, dict[str, Any]] | None:
    if not isinstance(operation.canonical_request, dict):
        return None
    tool_name = operation.tool_name
    if tool_name == "create_customer":
        return _reconcile_create_customer(db, operation, session)
    if tool_name == "book_appointment":
        return _reconcile_book_appointment(db, operation, session)
    if tool_name == "cancel_my_appointment":
        return _reconcile_cancel_appointment(db, operation, session)
    if tool_name == "reschedule_my_appointment":
        return _reconcile_reschedule_appointment(db, operation, session)
    if tool_name == "raise_ticket":
        return _reconcile_raise_ticket(db, operation, session)
    if tool_name == "close_ticket":
        return _reconcile_close_ticket(db, operation)
    return None


def _append_tool_result(
    db: Session,
    *,
    claim: ConversationTurnClaim,
    operation: ConversationToolOperation,
    succeeded: bool,
    error_code: str | None,
    tool_call_id: str | None = None,
    output: Any = None,
    resolution: dict[str, Any] | None = None,
    allow_inactive_session: bool = False,
) -> None:
    entity_type = operation.result_entity_type
    entity_id = operation.result_entity_id
    result_call_id = tool_call_id or operation.tool_call_id
    if result_call_id is None:
        raise RuntimeError("Tool result event requires a tool-call ID.")
    call_id_hash = hashlib.sha256(result_call_id.encode("utf-8")).hexdigest()
    event_data = {
        "operation_id": operation.id,
        "result_entity_type": entity_type,
        "result_entity_id": entity_id,
    }
    if resolution is not None:
        event_data["resolution"] = resolution
    append_conversation_event_in_transaction(
        db,
        business_id=claim.business_id,
        session_id=claim.session_id,
        sender="tool",
        message=_history_tool_content(
            operation.tool_name,
            output,
            succeeded=succeeded,
            error_code=error_code,
            canonical_args=_canonical_request_args(operation),
        ),
        event_type="tool_result" if succeeded else "tool_error",
        event_data=event_data,
        tool_call_id=result_call_id,
        tool_name=operation.tool_name,
        turn_id=claim.turn_id,
        tool_operation_id=operation.id,
        idempotency_key=f"tool-operation:{operation.id}:result:{call_id_hash}",
        allow_inactive_session=allow_inactive_session,
    )


def _execute_claimed_operation(
    request: Any,
    execute: Callable[[Any], ToolMessage],
    *,
    claim: ConversationTurnClaim,
    parent_context: Any,
    session_factory: sessionmaker,
) -> ToolMessage:
    call = request.tool_call
    call_id = call.get("id")
    tool_name = call.get("name")
    arguments = call.get("args")
    if not isinstance(call_id, str) or not isinstance(tool_name, str) or not isinstance(arguments, dict):
        raise HTTPException(status_code=422, detail="Malformed tool execution request.")
    argument_hash = hashlib.sha256(
        _canonical_json(arguments).encode("utf-8")
    ).hexdigest()
    operation_key = hashlib.sha256(
        f"{tool_name}\0{argument_hash}".encode("utf-8")
    ).hexdigest()

    replay: ToolMessage | None = None
    committed_operation_context: Any | None = None
    with session_factory() as operation_db:
        try:
            with operation_db.begin():
                _lock_and_validate_ownership(operation_db, claim)
                operation = _operation_for_call(
                    operation_db,
                    turn_id=claim.turn_id,
                    tool_call_id=call_id,
                )
                if operation is None:
                    operation = operation_db.scalar(
                        select(ConversationToolOperation)
                        .where(
                            ConversationToolOperation.turn_id == claim.turn_id,
                            ConversationToolOperation.operation_key == operation_key,
                        )
                        .with_for_update()
                    )
                if operation is None:
                    raise HTTPException(
                        status_code=409,
                        detail="Tool operation does not match its durable claim.",
                    )
                _validate_operation_call(
                    operation,
                    tool_name=tool_name,
                    argument_hash=argument_hash,
                    operation_key=operation_key,
                    tool_call_id=call_id,
                )
                if operation.status in {"succeeded", "failed"}:
                    replay = _stored_tool_message(operation_db, operation, call_id)
                    if replay is None:
                        _append_tool_result(
                            operation_db,
                            claim=claim,
                            operation=operation,
                            succeeded=operation.status == "succeeded",
                            error_code=operation.error_code,
                            tool_call_id=call_id,
                            output=(
                                operation.result_snapshot
                                if isinstance(operation.result_snapshot, dict)
                                else None
                            ),
                        )
                        replay_content = _safe_tool_content(
                            succeeded=operation.status == "succeeded",
                            error_code=operation.error_code,
                        )
                        if (
                            operation.status == "succeeded"
                            and isinstance(operation.result_snapshot, dict)
                        ):
                            replay_content = _canonical_json(operation.result_snapshot)
                        replay = ToolMessage(
                            content=replay_content,
                            tool_call_id=call_id,
                            name=tool_name,
                            status=(
                                "success"
                                if operation.status == "succeeded"
                                else "error"
                            ),
                        )
                elif operation.status != "pending":
                    raise HTTPException(
                        status_code=409,
                        detail="This tool operation requires reconciliation.",
                    )
                elif operation.claim_fencing_token != claim.fencing_token:
                    raise HTTPException(
                        status_code=409,
                        detail="Tool operation belongs to a stale turn owner.",
                    )
                else:
                    operation.status = "running"
                    operation.attempt_count += 1
                    operation.updated_at = _database_now(operation_db)
                    operation_db.flush()

                    operation_context = replace(
                        parent_context,
                        db=operation_db,
                        operation_transaction_managed=True,
                    )
                    context_token = set_context(operation_context)
                    try:
                        result = execute(request)
                    finally:
                        reset_context(context_token)

                    output = _parse_tool_output(result.content)
                    succeeded = result.status != "error" and output.get("success") is not False
                    if not succeeded:
                        raise _ToolExecutionFailed(result)
                    _lock_and_validate_ownership(operation_db, claim)
                    entity_type, entity_id = _operation_entity_reference(
                        tool_name,
                        output,
                    )
                    if (
                        tool_name == "create_customer"
                        and operation_context.customer_id is not None
                    ):
                        entity_type = "customer"
                        entity_id = str(operation_context.customer_id)
                    operation.status = "succeeded"
                    operation.completed_at = _database_now(operation_db)
                    operation.result_entity_type = entity_type
                    operation.result_entity_id = entity_id
                    operation.result_snapshot = _operation_result_snapshot(
                        tool_name=tool_name,
                        output=output,
                        operation=operation,
                        operation_context=operation_context,
                    )
                    operation.updated_at = operation.completed_at
                    _append_tool_result(
                        operation_db,
                        claim=claim,
                        operation=operation,
                        succeeded=True,
                        error_code=operation.error_code,
                        output=output,
                    )
                    replay = result
                    committed_operation_context = operation_context
        except _ToolExecutionFailed as exc:
            with operation_db.begin():
                _lock_and_validate_ownership(operation_db, claim)
                operation = _operation_for_call(
                    operation_db,
                    turn_id=claim.turn_id,
                    tool_call_id=call_id,
                )
                if operation is None:
                    operation = operation_db.scalar(
                        select(ConversationToolOperation)
                        .where(
                            ConversationToolOperation.turn_id == claim.turn_id,
                            ConversationToolOperation.operation_key == operation_key,
                        )
                        .with_for_update()
                    )
                if operation is None or operation.status != "pending":
                    raise HTTPException(
                        status_code=409,
                        detail="Tool operation state changed during failure handling.",
                    )
                operation.attempt_count += 1
                operation.status = "failed"
                operation.completed_at = _database_now(operation_db)
                operation.updated_at = operation.completed_at
                operation.error_code = "tool_execution_failed"
                failure_output = _parse_tool_output(exc.result.content)
                _append_tool_result(
                    operation_db,
                    claim=claim,
                    operation=operation,
                    succeeded=False,
                    error_code=operation.error_code,
                    output=failure_output,
                )
            return ToolMessage(
                content=_safe_tool_content(
                    succeeded=False,
                    error_code="tool_execution_failed",
                ),
                tool_call_id=call_id,
                name=tool_name,
                status="error",
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning(
                "Conversation tool operation failed (%s)",
                type(exc).__name__,
            )
            raise

        if committed_operation_context is not None:
            parent_context.customer_id = committed_operation_context.customer_id
            parent_context.customer_phone = committed_operation_context.customer_phone
            parent_context.customer_verified = (
                committed_operation_context.customer_verified
            )
            parent_context.verified_phone_hash = (
                committed_operation_context.verified_phone_hash
            )

    if replay is not None:
        return replay
    raise RuntimeError("Tool operation finished without a result.")


def wrap_tool_call(request: Any, execute: Callable[[Any], ToolMessage]) -> ToolMessage:
    context = get_context()
    claim = getattr(context, "turn_claim", None)
    session_factory = getattr(context, "operation_session_factory", None)
    if claim is None or session_factory is None:
        return execute(request)
    return _execute_claimed_operation(
        request,
        execute,
        claim=claim,
        parent_context=context,
        session_factory=session_factory,
    )


def _tool_call_ids_for_operation(
    db: Session,
    operation: ConversationToolOperation,
) -> list[str]:
    call_ids = list(
        dict.fromkeys(
            ref["tool_call_id"]
            for ref in _call_refs(operation)
            if isinstance(ref.get("tool_call_id"), str) and ref.get("tool_call_id")
        )
    )
    if call_ids:
        return call_ids
    events = db.scalars(
        select(ConversationMessage).where(
            ConversationMessage.turn_id == operation.turn_id,
            ConversationMessage.event_type == "tool_call",
        )
    ).all()
    call_ids = []
    for event in events:
        event_data = event.event_data
        references = (
            event_data.get("tool_operations")
            if isinstance(event_data, dict)
            else None
        )
        if not isinstance(references, list):
            continue
        operation_call_ids = {
            reference.get("tool_call_id")
            for reference in references
            if isinstance(reference, dict)
            and reference.get("operation_id") == operation.id
            and isinstance(reference.get("tool_call_id"), str)
        }
        if operation_call_ids:
            call_ids.extend(
                call["id"]
                for call in event.tool_calls or []
                if isinstance(call, dict)
                and isinstance(call.get("id"), str)
                and call.get("id") in operation_call_ids
                and call.get("id")
            )
    return list(dict.fromkeys(call_ids))


def _close_orphaned_tool_calls(
    db: Session,
    *,
    claim: ConversationTurnClaim,
    turn_id: str,
    allow_inactive_session: bool = False,
) -> int:
    """Append error events for persisted tool calls that have no result.

    Guarantees decode_history never sees unanswered tool calls after
    recovery or manual reconciliation. Idempotent via deterministic
    idempotency keys.
    """
    call_events = db.scalars(
        select(ConversationMessage).where(
            ConversationMessage.session_id == claim.session_id,
            ConversationMessage.turn_id == turn_id,
            ConversationMessage.event_type == "tool_call",
        )
    ).all()
    result_events = db.scalars(
        select(ConversationMessage).where(
            ConversationMessage.session_id == claim.session_id,
            ConversationMessage.turn_id == turn_id,
            ConversationMessage.event_type.in_(("tool_result", "tool_error")),
        )
    ).all()
    answered = {
        event.tool_call_id for event in result_events if event.tool_call_id
    }
    closed = 0
    for event in call_events:
        for call in event.tool_calls or []:
            if not isinstance(call, dict):
                continue
            call_id = call.get("id")
            name = call.get("name")
            if (
                not isinstance(call_id, str)
                or not call_id
                or call_id in answered
            ):
                continue
            if not isinstance(name, str) or not name:
                continue
            append_conversation_event_in_transaction(
                db,
                business_id=claim.business_id,
                session_id=claim.session_id,
                sender="tool",
                message=_safe_tool_content(
                    succeeded=False,
                    error_code="tool_execution_failed",
                ),
                event_type="tool_error",
                event_data={
                    "orphaned_tool_call": True,
                    "reason": "missing_tool_result",
                },
                tool_call_id=call_id,
                tool_name=name,
                turn_id=turn_id,
                idempotency_key=(
                    f"turn:{turn_id}:orphan-tool-error:"
                    f"{hashlib.sha256(call_id.encode('utf-8')).hexdigest()}"
                ),
                allow_inactive_session=allow_inactive_session,
            )
            answered.add(call_id)
            closed += 1
    return closed


def _resolve_operation_failure(
    db: Session,
    *,
    claim: ConversationTurnClaim,
    operation: ConversationToolOperation,
    error_code: str,
    call_ids: list[str],
    resolution: dict[str, Any] | None = None,
    allow_inactive_session: bool = False,
) -> None:
    now = _database_now(db)
    operation.status = "failed"
    operation.completed_at = now
    operation.updated_at = now
    operation.claim_fencing_token = claim.fencing_token
    operation.error_code = error_code
    for call_id in call_ids:
        _append_tool_result(
            db,
            claim=claim,
            operation=operation,
            succeeded=False,
            error_code=error_code,
            tool_call_id=call_id,
            resolution=resolution,
            allow_inactive_session=allow_inactive_session,
        )


def _prepare_transaction_boundary(db: Session) -> None:
    """End a read-only autobegun transaction before ``db.begin()``.

    Callers may hand in a session that already holds an autobegun
    transaction containing only reads (for example after route-level
    lookups). That transaction is rolled back so the service's atomic
    unit can begin. A transaction with pending writes is never
    discarded — ``Session.begin`` will raise instead, surfacing the
    caller bug rather than hiding it.
    """
    if db.in_transaction() and not (db.new or db.dirty or db.deleted):
        db.rollback()


def recover_pending_tool_operations(
    db: Session,
    claim: ConversationTurnClaim,
) -> None:
    _prepare_transaction_boundary(db)
    unresolved_operation = False
    with db.begin():
        active_session, _, _ = _lock_and_validate_ownership(db, claim)
        recoverable = db.scalars(
            select(ConversationToolOperation)
            .where(
                ConversationToolOperation.turn_id == claim.turn_id,
                ConversationToolOperation.status.in_(("pending", "uncertain")),
                (
                    ConversationToolOperation.claim_fencing_token.is_(None)
                    | (
                        ConversationToolOperation.claim_fencing_token
                        != claim.fencing_token
                    )
                ),
            )
            .order_by(ConversationToolOperation.created_at)
            .with_for_update()
        ).all()
        for operation in recoverable:
            call_ids = _tool_call_ids_for_operation(db, operation)
            if not call_ids and operation.tool_call_id is not None:
                call_ids = [operation.tool_call_id]
            mutating = operation.tool_name not in _READ_ONLY_TOOLS
            if not call_ids:
                if mutating:
                    operation.status = "uncertain"
                    operation.updated_at = _database_now(db)
                    operation.error_code = "missing_tool_call_identity"
                    unresolved_operation = True
                else:
                    # Read-only tools have no business side effects, so a
                    # missing durable call identity can never wedge a turn.
                    _resolve_operation_failure(
                        db,
                        claim=claim,
                        operation=operation,
                        error_code="unresolvable_operation",
                        call_ids=[],
                    )
                continue
            if operation.status == "uncertain":
                reconciled = _reconcile_uncertain_operation(
                    db,
                    operation,
                    active_session,
                )
                if reconciled is None:
                    if mutating:
                        unresolved_operation = True
                        continue
                    _resolve_operation_failure(
                        db,
                        claim=claim,
                        operation=operation,
                        error_code="unresolvable_operation",
                        call_ids=call_ids,
                    )
                    continue
                entity_type, entity_id, result_snapshot = reconciled
                operation.status = "succeeded"
                operation.result_entity_type = entity_type
                operation.result_entity_id = entity_id
                operation.result_snapshot = result_snapshot
                operation.claim_fencing_token = claim.fencing_token
                operation.completed_at = _database_now(db)
                operation.updated_at = operation.completed_at
                operation.error_code = None
                for call_id in call_ids:
                    _append_tool_result(
                        db,
                        claim=claim,
                        operation=operation,
                        succeeded=True,
                        error_code=None,
                        tool_call_id=call_id,
                        output=(
                            operation.result_snapshot
                            if isinstance(operation.result_snapshot, dict)
                            else None
                        ),
                    )
                continue
            operation.status = "failed"
            operation.completed_at = _database_now(db)
            operation.updated_at = operation.completed_at
            operation.claim_fencing_token = claim.fencing_token
            operation.error_code = "not_committed_before_recovery"
            for call_id in call_ids:
                _append_tool_result(
                    db,
                    claim=claim,
                    operation=operation,
                    succeeded=False,
                    error_code=operation.error_code,
                    tool_call_id=call_id,
                )
        if not unresolved_operation:
            _close_orphaned_tool_calls(db, claim=claim, turn_id=claim.turn_id)
    if unresolved_operation:
        with db.begin():
            _, turn = _lock_session_and_turn(db, claim)
            if (
                turn.status == "running"
                and turn.fencing_token == claim.fencing_token
            ):
                now = _database_now(db)
                turn.status = "failed"
                turn.completed_at = now
                turn.lease_expires_at = None
                turn.failure_code = "execution_outcome_unknown"
                turn.updated_at = now
                db.flush()
        raise HTTPException(
            status_code=409,
            detail=(
                "A tool operation remains uncertain and requires manual "
                "reconciliation; it was not retried."
            ),
        )


def resolve_turn_operation_reconciliation(
    db: Session,
    *,
    business_id: int,
    turn_id: str,
    resolved_by: str,
    confirm_no_business_effect: bool = False,
) -> dict[str, Any]:
    """Resolve a terminally failed turn's unfinished tool operations.

    Authorized callers (staff API) use this after a turn failed with
    ``execution_outcome_unknown``. Pending operations are failed safely
    (they never executed). Uncertain operations are first reconciled
    against authoritative business state; read-only operations that
    cannot be reconciled are failed because they have no side effects.
    Mutating operations that remain unreconciled require explicit
    ``confirm_no_business_effect`` attestation and are recorded as
    manually resolved failures with the resolver identity in the
    persisted event audit data.

    The turn is then marked terminally failed with
    ``reconciliation_resolved`` so the session can accept new turns.

    Retention note: sessions containing operations resolved through
    this path (``error_code='manual_resolution'``) must be excluded
    from conversation-message cleanup so the resolver identity and
    basis recorded in the ``tool_error`` event audit data survive.
    """
    if (
        not isinstance(resolved_by, str)
        or not resolved_by.strip()
        or len(resolved_by) > 255
    ):
        raise HTTPException(
            status_code=422,
            detail="A resolver identity is required.",
        )
    resolved_by = resolved_by.strip()
    summary: dict[str, Any] = {
        "turn_id": turn_id,
        "already_resolved": False,
        "succeeded": 0,
        "failed": 0,
        "orphaned_calls_closed": 0,
    }
    _prepare_transaction_boundary(db)
    with db.begin():
        turn = db.scalar(
            select(ConversationTurn)
            .where(
                ConversationTurn.id == turn_id,
                ConversationTurn.business_id == business_id,
            )
            .with_for_update()
        )
        if turn is None:
            raise HTTPException(status_code=404, detail="Conversation turn not found.")
        if (
            turn.status == "failed"
            and turn.failure_code == "reconciliation_resolved"
        ):
            summary["already_resolved"] = True
            return summary
        if not (
            turn.status == "failed"
            and turn.failure_code == "execution_outcome_unknown"
        ):
            raise HTTPException(
                status_code=409,
                detail="This turn does not require reconciliation.",
            )
        session = db.scalar(
            select(ConversationSession)
            .where(
                ConversationSession.id == turn.session_id,
                ConversationSession.business_id == business_id,
            )
            .with_for_update()
        )
        if session is None:
            raise HTTPException(status_code=404, detail="Conversation session not found.")

        claim = ConversationTurnClaim(
            turn_id=turn.id,
            session_id=turn.session_id,
            business_id=business_id,
            fencing_token=turn.fencing_token,
            attempt_count=turn.attempt_count,
        )
        operations = db.scalars(
            select(ConversationToolOperation)
            .where(
                ConversationToolOperation.turn_id == turn.id,
                ConversationToolOperation.status.in_(("pending", "uncertain")),
            )
            .order_by(ConversationToolOperation.created_at)
            .with_for_update()
        ).all()

        mutating_manual = []
        for operation in operations:
            call_ids = _tool_call_ids_for_operation(db, operation)
            if not call_ids and operation.tool_call_id is not None:
                call_ids = [operation.tool_call_id]
            if operation.status == "pending":
                _resolve_operation_failure(
                    db,
                    claim=claim,
                    operation=operation,
                    error_code="not_committed_before_recovery",
                    call_ids=call_ids,
                    resolution={
                        "actor": resolved_by,
                        "basis": "pending_never_executed",
                    },
                    allow_inactive_session=True,
                )
                summary["failed"] += 1
                continue

            reconciled = _reconcile_uncertain_operation(db, operation, session)
            if reconciled is not None:
                entity_type, entity_id, result_snapshot = reconciled
                now = _database_now(db)
                operation.status = "succeeded"
                operation.result_entity_type = entity_type
                operation.result_entity_id = entity_id
                operation.result_snapshot = result_snapshot
                operation.claim_fencing_token = turn.fencing_token
                operation.completed_at = now
                operation.updated_at = now
                operation.error_code = None
                for call_id in call_ids:
                    _append_tool_result(
                        db,
                        claim=claim,
                        operation=operation,
                        succeeded=True,
                        error_code=None,
                        tool_call_id=call_id,
                        output=(
                            result_snapshot
                            if isinstance(result_snapshot, dict)
                            else None
                        ),
                        allow_inactive_session=True,
                    )
                summary["succeeded"] += 1
                continue

            if operation.tool_name not in _READ_ONLY_TOOLS:
                mutating_manual.append((operation, call_ids))
                continue

            _resolve_operation_failure(
                db,
                claim=claim,
                operation=operation,
                error_code="unresolvable_operation",
                call_ids=call_ids,
                resolution={
                    "actor": resolved_by,
                    "basis": "read_only_no_business_effect",
                },
                allow_inactive_session=True,
            )
            summary["failed"] += 1

        if mutating_manual and not confirm_no_business_effect:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Reconciling mutating tool operations as failed requires "
                    "confirm_no_business_effect after verifying business state."
                ),
            )
        for operation, call_ids in mutating_manual:
            _resolve_operation_failure(
                db,
                claim=claim,
                operation=operation,
                error_code="manual_resolution",
                call_ids=call_ids,
                resolution={
                    "actor": resolved_by,
                    "basis": "manual_confirmed_no_business_effect",
                },
                allow_inactive_session=True,
            )
            summary["failed"] += 1

        summary["orphaned_calls_closed"] = _close_orphaned_tool_calls(
            db,
            claim=claim,
            turn_id=turn.id,
            allow_inactive_session=True,
        )

        now = _database_now(db)
        turn.failure_code = "reconciliation_resolved"
        if turn.completed_at is None:
            turn.completed_at = now
        turn.lease_expires_at = None
        turn.updated_at = now
        db.flush()
    return summary
